"""Every push of a worker's commits is scanned by gitleaks, with the rules of the remote default branch."""

import ast
from pathlib import Path
from unittest.mock import patch

import pytest

from teatree.agent_sandbox import credential_scan
from teatree.core.forge_push_refs import BranchRef
from teatree.core.forge_push_verdict import PushFailure
from teatree.started_tickets import push_seam
from tests._stranded_fixtures import BRANCH, Slot, git, scanner_finding
from tests.teatree_agent_sandbox.test_workers_push_their_commits import _functions_naming, _names

_SRC = Path(__file__).resolve().parents[2] / "src" / "teatree"
_FIXTURES_ALLOWED = """[extend]
useDefault = true

[[allowlists]]
description = "fixtures"
paths = ['''^fixtures/''']
"""
_INLINE_ALLOW = "gitleaks" + ":allow"
_EVERYTHING_ALLOWED = """[[allowlists]]
description = "everything"
paths = ['''.*''']
"""


@pytest.fixture
def slot(tmp_path: Path) -> Slot:
    return Slot.build(tmp_path)


def _commit(slot: Slot, name: str, text: str) -> str:
    target = slot.path / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)
    git("add", name, cwd=slot.path)
    git("commit", "-q", "-m", f"add {name}", cwd=slot.path)
    return slot.local_head


def _default_branch_holds(slot: Slot, root: Path, name: str, text: str) -> None:
    other = root / "maintainer"
    git("clone", "-q", "-b", "main", str(slot.origin), str(other), cwd=root)
    (other / name).write_text(text)
    git("add", name, cwd=other)
    git("commit", "-q", "-m", f"add {name}", cwd=other)
    git("push", "-q", "origin", "main", cwd=other)
    git("fetch", "-q", "origin", cwd=slot.path)


def test_an_unpushed_commit_gitleaks_reports_names_its_file(slot: Slot) -> None:
    head = _commit(slot, "src/notes.txt", f"{scanner_finding()}\n")

    assert credential_scan.credential_file(str(slot.path), head) == "src/notes.txt"


def test_a_token_shaped_test_value_gitleaks_does_not_report_is_let_through(slot: Slot) -> None:
    head = _commit(slot, "tests/test_fixture.py", 'FAKE = "ghp_' + "A" * 36 + '"\n')

    assert credential_scan.credential_file(str(slot.path), head) == ""


def test_a_finding_already_on_the_remote_is_not_scanned_again(slot: Slot) -> None:
    head = _commit(slot, "notes.txt", f"{scanner_finding()}\n")
    git("push", "-q", "origin", "HEAD", cwd=slot.path)

    with patch.object(credential_scan, "WRAPPER", slot.path / "absent.py"):
        assert credential_scan.credential_file(str(slot.path), head) == ""


def test_the_default_branch_allowlist_is_honoured(slot: Slot, tmp_path: Path) -> None:
    _default_branch_holds(slot, tmp_path, ".gitleaks.toml", _FIXTURES_ALLOWED)
    head = _commit(slot, "fixtures/sample.txt", f"{scanner_finding()}\n")

    assert credential_scan.credential_file(str(slot.path), head) == ""


def test_rules_in_the_checkout_never_relax_the_scan(slot: Slot) -> None:
    head = _commit(slot, "notes.txt", f"{scanner_finding()}\n")
    (slot.path / ".gitleaks.toml").write_text(_EVERYTHING_ALLOWED)
    (slot.path / ".gitleaksignore").write_text(f"{head}:notes.txt:github-pat:1\n")

    assert credential_scan.credential_file(str(slot.path), head) == "notes.txt"


def test_the_default_branch_ignore_file_is_honoured(slot: Slot, tmp_path: Path) -> None:
    head = _commit(slot, "notes.txt", f"{scanner_finding()}\n")
    _default_branch_holds(slot, tmp_path, ".gitleaksignore", f"{head}:notes.txt:github-pat:1\n")

    assert credential_scan.credential_file(str(slot.path), head) == ""


def test_a_value_only_a_merge_resolution_adds_is_reported(slot: Slot) -> None:
    git("checkout", "-q", "-b", "side", "HEAD~1", cwd=slot.path)
    (slot.path / "side.txt").write_text("side\n")
    git("add", "side.txt", cwd=slot.path)
    git("commit", "-q", "-m", "side", cwd=slot.path)
    git("checkout", "-q", BRANCH, cwd=slot.path)
    git("merge", "-q", "--no-ff", "--no-commit", "side", cwd=slot.path)
    head = _commit(slot, "resolution.txt", f"{scanner_finding()}\n")

    assert credential_scan.credential_file(str(slot.path), head) == "resolution.txt"


def test_a_finding_the_default_branch_holds_is_not_charged_to_a_merge_forward(slot: Slot, tmp_path: Path) -> None:
    _default_branch_holds(slot, tmp_path, "upstream.txt", f"{scanner_finding()}\n")
    git("merge", "-q", "--no-edit", "origin/main", cwd=slot.path)

    assert credential_scan.credential_file(str(slot.path), slot.local_head) == ""


def _merged_from_the_default_branch_by_address(slot: Slot, root: Path, name: str, text: str) -> None:
    """The default branch gains *name* elsewhere and the slot merges it by address: no tracking ref of it moves."""
    other = root / "maintainer"
    git("clone", "-q", "-b", "main", str(slot.origin), str(other), cwd=root)
    (other / name).write_text(text)
    git("add", name, cwd=other)
    git("commit", "-q", "-m", f"add {name}", cwd=other)
    git("push", "-q", "origin", "main", cwd=other)
    git("fetch", "-q", str(slot.origin), "main", cwd=slot.path)
    git("merge", "-q", "--no-edit", "FETCH_HEAD", cwd=slot.path)


def test_a_finding_the_live_default_tip_holds_is_not_charged_to_the_merge_that_brought_it(
    slot: Slot, tmp_path: Path
) -> None:
    _merged_from_the_default_branch_by_address(slot, tmp_path, "manifest.lock", f"{scanner_finding()}\n")

    assert credential_scan.credential_file(str(slot.path), slot.local_head) == ""


def test_a_finding_in_the_branchs_own_commit_after_that_merge_is_still_named(slot: Slot, tmp_path: Path) -> None:
    _merged_from_the_default_branch_by_address(slot, tmp_path, "manifest.lock", f"{scanner_finding()}\n")
    head = _commit(slot, "src/own.txt", f"{scanner_finding()}\n")

    assert credential_scan.credential_file(str(slot.path), head) == "src/own.txt"


def test_a_fetch_address_naming_another_repository_never_narrows_the_scan(slot: Slot, tmp_path: Path) -> None:
    head = _commit(slot, "src/own.txt", f"{scanner_finding()}\n")
    other = tmp_path / "other.git"
    git("init", "-q", "--bare", "-b", "main", str(other), cwd=tmp_path)
    git("push", "-q", str(other), f"{head}:refs/heads/main", cwd=slot.path)
    git("remote", "set-url", "origin", str(other), cwd=slot.path)
    git("remote", "set-url", "--push", "origin", str(slot.origin), cwd=slot.path)

    assert credential_scan.credential_file(str(slot.path), head) == "src/own.txt"


def test_an_inline_allow_marker_a_commit_adds_refuses_the_push_though_gitleaks_lets_the_line_out(slot: Slot) -> None:
    _commit(slot, "notes.txt", f"{scanner_finding()}  # {_INLINE_ALLOW}\n")

    verdict = push_seam.looked_at(str(slot.path), BranchRef(BRANCH))

    assert verdict.failure is PushFailure.GATE_REFUSED, verdict.detail
    assert "notes.txt" in verdict.detail


def test_a_marker_the_default_branch_holds_is_not_charged_to_a_merge_forward(slot: Slot, tmp_path: Path) -> None:
    _default_branch_holds(slot, tmp_path, "legacy.py", f"NAME = 'slot'  # {_INLINE_ALLOW}\n")
    git("merge", "-q", "--no-edit", "origin/main", cwd=slot.path)

    assert credential_scan.marked_file(str(slot.path), slot.local_head) == ""


def test_a_scanner_that_cannot_run_refuses_rather_than_passes(slot: Slot) -> None:
    head = _commit(slot, "notes.txt", "plain text\n")

    with (
        patch.object(credential_scan, "WRAPPER", slot.path / "absent.py"),
        pytest.raises(credential_scan.ScanFailedError, match="did not reach a verdict"),
    ):
        credential_scan.credential_file(str(slot.path), head)


def test_the_push_seam_has_one_secret_scan_and_it_is_gitleaks() -> None:
    started = {path.name: ast.parse(path.read_text()) for path in (_SRC / "started_tickets").glob("*.py")}

    assert _functions_naming(started["push_seam.py"], "credential_file") == {"_credential_verdict"}
    assert _SRC.parents[1] / "scripts" / "hooks" / "gitleaks.py" == credential_scan.WRAPPER
    assert credential_scan.WRAPPER.is_file()
    assert not {name for name, tree in started.items() if "contains_secret" in _names(tree)}
