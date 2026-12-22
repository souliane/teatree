from io import StringIO
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from teatree.mutant_table.change import ChangeSet
from teatree.mutant_table.engine import ENGINE
from teatree.mutant_table.receipt import MutantTable
from teatree.quality.kill_matrix import KillRow
from tests._mutant_table_kit import PYPROJECT, commit, feature_branch, git

_SLUG = "example-group/tooling/example-factory"
_TESTS = "def test_kept():\n    assert 1\n\n\ndef test_pinned():\n    assert 2\n\n\ndef test_empty():\n    assert 3\n"
_KEPT = "tests/test_a.py::test_kept"
_PINNED = "tests/test_a.py::test_pinned"
_EMPTY = "tests/test_a.py::test_empty"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    trunk = {"pyproject.toml": PYPROJECT}
    work = feature_branch(tmp_path / "work", trunk, {"tests/test_a.py": _TESTS})
    git(work, "remote", "add", "origin", f"https://gitlab.com/{_SLUG}.git")
    return work


def _write_table(repo: Path) -> ChangeSet:
    change = ChangeSet.read(repo)
    rows = (
        KillRow(_KEPT, ("m1",), (), (), ()),
        KillRow(_PINNED, ("m2",), (), (), ()),
        KillRow(_EMPTY, (), ("m1", "m2"), (), ()),
    )
    MutantTable(change.head, change.base, ENGINE, rows, change.pool, change.blobs).write(repo)
    return change


def _run(*args: str) -> str:
    out = StringIO()
    err = StringIO()
    call_command("mutant_table", *args, stdout=out, stderr=err)
    return out.getvalue() + err.getvalue()


def test_show_prints_each_mutant_with_its_killers_and_a_verdict_per_added_test(repo: Path) -> None:
    _write_table(repo)

    output = _run("show", "--repo", str(repo))

    assert f"- m1: {_KEPT}" in output
    assert f"- {_KEPT}: kept" in output
    assert f"- {_EMPTY}: LISTED {_EMPTY}: kills no mutant" in output


def test_show_without_a_table_for_this_head_fails_naming_the_measure_command(repo: Path) -> None:
    with pytest.raises(CommandError, match="mutant_table measure"):
        _run("show", "--repo", str(repo))


def test_check_warns_with_the_listing_until_the_listed_test_is_justified(repo: Path) -> None:
    _write_table(repo)

    out, err = StringIO(), StringIO()
    call_command("mutant_table", "check", "--repo", str(repo), stdout=out, stderr=err)
    assert out.getvalue() == ""
    assert f"{_EMPTY}: kills no mutant" in err.getvalue()
    assert "advisory" in err.getvalue()

    _run("justify", _EMPTY, "--why", "pins a prose rule no mutant expresses", "--repo", str(repo))
    assert "no added test is listed" in _run("check", "--repo", str(repo))


def test_a_justification_is_refused_for_a_test_the_change_did_not_add(repo: Path) -> None:
    with pytest.raises(CommandError, match="not a test this change adds"):
        _run("justify", "tests/test_a.py::test_nowhere", "--why", "x", "--repo", str(repo))


def test_measure_refuses_when_the_head_is_not_the_one_the_caller_tested(repo: Path) -> None:
    with pytest.raises(CommandError, match="commit first"):
        _run("measure", "--expect-sha", "f" * 40, "--repo", str(repo))


def test_measure_rewrites_the_table_for_a_new_head_from_the_rows_it_can_reuse(repo: Path) -> None:
    _write_table(repo)
    moved = commit(repo, {"README.md": "docs only\n"})

    output = _run("measure", "--expect-sha", moved, "--repo", str(repo))

    table = MutantTable.read(repo)
    assert table is not None
    assert table.head == moved
    assert {row.node for row in table.rows} == {_KEPT, _PINNED, _EMPTY}
    assert f"measured 3 test(s) at {moved[:8]}" in output


def test_check_on_a_deleted_branch_push_passes(repo: Path) -> None:
    with patch.dict("os.environ", {"PRE_COMMIT_TO_REF": "0" * 40}):
        assert "no added test is listed" in _run("check", "--repo", str(repo))


def test_check_reads_the_ref_being_pushed_not_the_checked_out_head(repo: Path) -> None:
    change = ChangeSet.read(repo)
    rows = tuple(KillRow(node, (f"m{index}",), (), (), ()) for index, node in enumerate(sorted(change.pool)))
    MutantTable(change.head, change.base, ENGINE, rows, change.pool, change.blobs).write(repo)
    measured = change.head
    commit(repo, {"tests/test_b.py": "def test_unmeasured():\n    assert 4\n"})

    with patch.dict("os.environ", {"PRE_COMMIT_TO_REF": measured}):
        assert "no added test is listed" in _run("check", "--repo", str(repo))
    assert "has no mutant table" in _run("check", "--repo", str(repo))


def test_check_judges_the_remote_being_pushed_to_not_origin(repo: Path) -> None:
    git(repo, "remote", "set-url", "origin", "https://gitlab.com/example-group/example-product.git")
    git(repo, "remote", "add", "deploy", f"https://gitlab.com/{_SLUG}.git")

    assert "no added test is listed" in _run("check", "--repo", str(repo))
    with patch.dict("os.environ", {"PRE_COMMIT_REMOTE_NAME": "deploy"}):
        assert "has no mutant table" in _run("check", "--repo", str(repo))


@pytest.mark.parametrize("verb", [["measure", "--expect-sha", "a" * 40], ["show"], ["justify", _KEPT, "--why", "x"]])
def test_a_repo_other_than_the_factorys_two_is_refused_by_every_verb_that_would_work_on_it(
    repo: Path, verb: list[str]
) -> None:
    git(repo, "remote", "set-url", "origin", "https://gitlab.com/example-group/example-product.git")

    with pytest.raises(CommandError, match="the factory's own repositories only"):
        _run(*verb, "--repo", str(repo))
