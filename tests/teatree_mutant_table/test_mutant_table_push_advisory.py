import json
import os
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, cast
from unittest.mock import patch

import pytest
import typer
from django.core.exceptions import ImproperlyConfigured
from typer.testing import CliRunner

from teatree.agent_sandbox import git_guard
from teatree.cli.push import push
from teatree.core.forge_push import PushOutcome
from teatree.core.forge_push_verdict import CredentialSource, PushFailure
from teatree.core.models import Worktree
from teatree.core.push.pr_head_check import PrHeadStatus, PrHeadVerdict
from teatree.core.runners.ship import ShipExecutor
from teatree.mutant_table.change import ChangeSet
from teatree.mutant_table.push_advisory import advisory, findings, warn_before_push
from teatree.mutant_table.receipt import Justifications, MutantTable, store_path
from teatree.quality.kill_matrix import KillRow
from tests._forge_rules_git_kit import IDENTITY, SRC, guard_command
from tests._mutant_table_kit import commit, git
from tests._test_home import home_under

if TYPE_CHECKING:
    from teatree.core.backend_protocols import CodeHostBackend
    from teatree.core.models import Ticket
    from teatree.core.models.types import TicketExtra

_BASE = "def test_old():\n    assert 1\n"
_SLUG = "example-group/tooling/example-factory"
_app = typer.Typer()
_app.command()(push)
_runner = CliRunner()


def _clone_of(tmp_path: Path, slug: str) -> Path:
    bare = tmp_path / "remote" / "bare.git"
    bare.mkdir(parents=True)
    git(bare, "init", "--bare", "-b", "main")
    work = tmp_path / "work"
    work.mkdir()
    git(work, "init", "-b", "main")
    git(work, "remote", "add", "origin", f"https://gitlab.com/{slug}.git")
    home = home_under(tmp_path)
    (home / ".gitconfig").write_text(f'[url "{bare}"]\n\tinsteadOf = https://gitlab.com/{slug}.git\n', encoding="utf-8")
    commit(work, {"tests/test_a.py": _BASE})
    git(work, "push", "-u", "origin", "main", global_config=_global_config(work))
    git(work, "checkout", "-b", "feature")
    return work


def _global_config(work: Path) -> Path:
    return work.parent / "home" / ".gitconfig"


@pytest.fixture
def work(tmp_path: Path) -> Path:
    return _clone_of(tmp_path, _SLUG)


def _remote_branches(work: Path) -> str:
    return git(work, "ls-remote", "--heads", "origin", "feature", global_config=_global_config(work))


def _add_test(work: Path) -> ChangeSet:
    commit(work, {"tests/test_a.py": _BASE + "\n\ndef test_new():\n    assert 2\n"})
    return ChangeSet.read(work)


def _measure(work: Path, change: ChangeSet, *rows: KillRow) -> None:
    hashes = {**change.pool}
    MutantTable(change.head, change.base, "test", rows, hashes, {}).write(work)


def _kills(node: str, *mutants: str) -> KillRow:
    return KillRow(node, mutants, () if mutants else ("m9",), (), ())


def _push_via_cli(work: Path, *, json_output: bool = False) -> tuple[int, str]:
    with patch.dict("os.environ", {"FACTORY_INVOCATION_CWD": str(work)}):
        result = _runner.invoke(_app, ["--repo", str(work), *(["--json"] if json_output else [])])
    if result.exception and not isinstance(result.exception, SystemExit):
        raise result.exception
    output = result.stdout if json_output else result.output
    if result.exception and result.exit_code:
        output += f"\n{type(result.exception).__name__}: {result.exception}"
    return result.exit_code, output


def test_a_head_that_adds_no_tests_is_not_reported(work: Path) -> None:
    commit(work, {"src/x.py": "x = 1\n"})

    assert findings(work) == ""


def test_a_head_that_adds_tests_with_no_table_is_reported_naming_the_measure_command(work: Path) -> None:
    change = _add_test(work)

    text = findings(work)

    assert f"t3 teatree mutant_table measure --expect-sha {change.head}" in text
    assert "has no mutant table" in text


def test_a_table_measured_at_another_head_counts_as_no_table(work: Path) -> None:
    change = _add_test(work)
    MutantTable("e" * 40, change.base, "test", (), {}, {}).write(work)

    assert "has no mutant table" in findings(work)


def test_a_listed_test_is_reported_with_its_node_and_reason(work: Path) -> None:
    change = _add_test(work)
    _measure(work, change, _kills("tests/test_a.py::test_old", "m1"), _kills("tests/test_a.py::test_new"))

    text = findings(work)

    assert "tests/test_a.py::test_new: kills no mutant" in text
    assert "t3 teatree mutant_table justify <node> --why <reason>" in text


def test_a_justified_listed_test_is_not_reported_until_the_test_is_edited(work: Path) -> None:
    change = _add_test(work)
    _measure(work, change, _kills("tests/test_a.py::test_old", "m1"), _kills("tests/test_a.py::test_new"))
    node = "tests/test_a.py::test_new"
    Justifications.read(work).with_entry(node, change.added[node], "pins a prose rule").write(work)
    assert findings(work) == ""

    commit(work, {"tests/test_a.py": _BASE + "\n\ndef test_new():\n    assert 3\n"})
    _measure(work, ChangeSet.read(work), _kills("tests/test_a.py::test_old", "m1"), _kills(node))

    assert node in findings(work)


def test_a_measured_unique_test_is_not_reported(work: Path) -> None:
    change = _add_test(work)
    _measure(work, change, _kills("tests/test_a.py::test_old", "m1"), _kills("tests/test_a.py::test_new", "m2"))

    assert findings(work) == ""


@pytest.mark.parametrize("has_table", [False, True], ids=["missing", "listed"])
def test_t3_push_warns_and_pushes_a_head_with_mutation_findings(
    work: Path, caplog: pytest.LogCaptureFixture, *, has_table: bool
) -> None:
    change = _add_test(work)
    if has_table:
        _measure(work, change, _kills("tests/test_a.py::test_new"))

    def local_push(**_options: object) -> PushOutcome:
        git(work, "push", "origin", "feature", global_config=_global_config(work))
        return PushOutcome(
            ok=True,
            branch="feature",
            remote="origin",
            credential_source=CredentialSource.AMBIENT,
            pushed_sha=change.head,
        )

    with patch("teatree.core.forge_push.push_branch", side_effect=local_push) as real_push:
        code, output = _push_via_cli(work, json_output=True)

    assert code == 0
    assert json.loads(output)["pushed_sha"] == change.head
    expected = "tests/test_a.py::test_new: kills no mutant" if has_table else "has no mutant table"
    assert expected in caplog.text
    assert "advisory" in caplog.text
    real_push.assert_called_once()
    assert _remote_branches(work).split()[0] == change.head


@pytest.mark.parametrize(
    ("receipt_name", "corruption"),
    [
        ("mutant-table.json", b"{broken"),
        ("mutant-table.json", b"\xff"),
        ("mutant-justifications.json", b'{"tests/test_a.py::test_new": {"why": "pins prose"}}'),
    ],
    ids=["json", "encoding", "missing-justification-hash"],
)
def test_a_corrupt_receipt_warns_without_overriding_the_pushs_own_refusal(
    work: Path, caplog: pytest.LogCaptureFixture, receipt_name: str, corruption: bytes
) -> None:
    change = _add_test(work)
    _measure(work, change, _kills("tests/test_a.py::test_new"))
    store_path(work, receipt_name).write_bytes(corruption)

    denied = PushOutcome(
        ok=False,
        branch="feature",
        remote="origin",
        credential_source=CredentialSource.AMBIENT,
        failure=PushFailure.GATE_REFUSED,
        detail="existing safety guard",
    )
    with patch("teatree.core.forge_push.push_branch", return_value=denied) as real_push:
        code, output = _push_via_cli(work)

    assert code == 4
    assert "could not read the change" in caplog.text
    assert "existing safety guard" in output
    real_push.assert_called_once()


def test_a_changed_test_file_that_does_not_parse_warns_without_aborting_the_push(
    work: Path, caplog: pytest.LogCaptureFixture
) -> None:
    commit(work, {"tests/test_a.py": _BASE + "\n\ndef test_new(:\n    assert 2\n"})

    warn_before_push(repo=str(work), remote="origin", branch="feature")

    assert "does not block the push" in caplog.text
    assert "could not read the change" in caplog.text


def test_a_branch_that_does_not_exist_is_left_to_the_pushs_own_refusal(
    work: Path, caplog: pytest.LogCaptureFixture
) -> None:
    warn_before_push(repo=str(work), remote="origin", branch="no-such-branch")
    assert caplog.text == ""


def test_a_repo_other_than_the_factorys_own_is_never_gated(tmp_path: Path) -> None:
    other = _clone_of(tmp_path, "example-group/example-product")
    _add_test(other)

    assert findings(other) == ""


_CANARY = "push-advisory-canary-5d1e"
_FACTORY_URL = f"https://gitlab.com/{_SLUG}.git"


@pytest.mark.parametrize(
    "url",
    [_FACTORY_URL, f"git@gitlab.com:{_SLUG}.git", f"https://oauth2:{_CANARY}@gitlab.com/{_SLUG}.git"],
    ids=["https", "scp", "https-with-credential"],
)
def test_a_url_remote_naming_the_factory_gets_the_advisory(work: Path, url: str) -> None:
    change = _add_test(work)

    text = advisory(work, change.head, url)

    assert "has no mutant table" in text
    assert "does not block the push" in text
    assert _CANARY not in text


def test_a_url_remote_naming_another_repo_is_never_gated(work: Path) -> None:
    change = _add_test(work)

    assert advisory(work, change.head, "https://gitlab.com/example-group/example-product.git") == ""


def test_warn_before_push_with_a_url_remote_warns_and_returns(work: Path, caplog: pytest.LogCaptureFixture) -> None:
    _add_test(work)

    assert warn_before_push(repo=str(work), remote=_FACTORY_URL, branch="feature") is None
    assert "does not block the push" in caplog.text


@pytest.fixture
def ship_executor() -> ShipExecutor:
    return object.__new__(ShipExecutor)


def test_the_ship_executor_warns_then_runs_the_existing_currency_guard(
    work: Path, ship_executor: ShipExecutor, caplog: pytest.LogCaptureFixture
) -> None:
    _add_test(work)

    with (
        patch.object(ShipExecutor, "_check_branch_currency", return_value="existing currency guard") as currency,
        patch("teatree.core.runners.ship.record_ship_checks"),
        patch("teatree.core.runners.ship.push_branch") as real_push,
    ):
        result = ship_executor._push_and_open(
            cast("Ticket", None),
            cast("TicketExtra", {}),
            cast("CodeHostBackend", None),
            Worktree(repo_path=str(work), branch="feature"),
        )

    assert not result.ok
    assert result.detail == "existing currency guard"
    assert "has no mutant table" in caplog.text
    currency.assert_called_once()
    real_push.assert_not_called()
    assert _remote_branches(work) == ""


UNREADABLE_REGISTRIES = [ImproperlyConfigured("broken")]


@pytest.mark.parametrize("error", UNREADABLE_REGISTRIES, ids=type)
@pytest.mark.parametrize(
    ("head_status", "expected_code"), [(PrHeadStatus.NO_OPEN_PR, 0), (PrHeadStatus.UNVERIFIABLE, 7)]
)
def test_t3_push_keeps_the_head_check_when_the_advisory_cannot_be_looked_up(
    work: Path, error: Exception, head_status: PrHeadStatus, expected_code: int
) -> None:
    _add_test(work)
    pushed = PushOutcome(ok=True, branch="feature", remote="origin", credential_source=CredentialSource.AMBIENT)

    with (
        patch("teatree.core.overlay_loader.get_all_overlays", side_effect=error),
        patch("teatree.core.forge_push.push_branch", return_value=pushed) as real_push,
        patch("teatree.cli.push.confirm_pr_head", return_value=PrHeadVerdict(head_status, "fake forge head")) as head,
    ):
        code, output = _push_via_cli(work, json_output=True)

    assert code == expected_code, output
    real_push.assert_called_once()
    head.assert_called_once()


@pytest.mark.parametrize("error", UNREADABLE_REGISTRIES, ids=type)
def test_the_ship_executor_goes_on_to_the_currency_guard_when_the_advisory_cannot_be_looked_up(
    work: Path, ship_executor: ShipExecutor, error: Exception
) -> None:
    _add_test(work)

    with (
        patch("teatree.core.overlay_loader.get_all_overlays", side_effect=error),
        patch.object(ShipExecutor, "_check_branch_currency", return_value="existing currency guard") as currency,
        patch("teatree.core.runners.ship.record_ship_checks"),
    ):
        result = ship_executor._push_and_open(
            cast("Ticket", None),
            cast("TicketExtra", {}),
            cast("CodeHostBackend", None),
            Worktree(repo_path=str(work), branch="feature"),
        )

    assert result.detail == "existing currency guard"
    currency.assert_called_once()


def _through_the_guard(work: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {"PATH": os.environ["PATH"], "PYTHONPATH": str(SRC), **IDENTITY}
    command = [*guard_command(work.parent / "home"), "-C", str(work), *args]
    return subprocess.run(command, env=env, capture_output=True, text=True, check=False)


def test_the_deployed_git_guard_serves_the_fixture_clone_and_honours_its_global_rewrite(work: Path) -> None:
    served = _through_the_guard(work, "ls-remote", "--heads", "origin", "main")

    assert served.returncode == 0, served.stderr
    assert served.stdout.split()[0] == git(work, "rev-parse", "main")


def test_a_repository_local_rewrite_is_still_refused_by_the_guard(work: Path) -> None:
    git(work, "config", f"url.{work.parent / 'remote' / 'bare.git'}.insteadOf", f"https://gitlab.com/{_SLUG}.git")

    refused = _through_the_guard(work, "status")

    assert refused.returncode == git_guard.EX_UNAVAILABLE
    assert "insteadof" in refused.stderr.lower()
    assert "does not list" in refused.stderr
