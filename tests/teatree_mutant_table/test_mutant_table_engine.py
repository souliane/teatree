import fcntl
import re
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from teatree.mutant_table.change import ChangeSet
from teatree.mutant_table.engine import ENGINE, MeasureError, MutantRun, Runners, mutmut_config
from teatree.mutant_table.receipt import MutantTable, store_path
from teatree.mutant_table.verdict import Listing, Reason, listings
from teatree.quality.kill_matrix import KillRow
from tests._mutant_table_kit import PYPROJECT, commit, feature_branch, git, needs_mutmut

_SOURCE = "def add(a, b):\n    return a + b\n\n\ndef sub(a, b):\n    return a - b\n"
_TESTS = """from calc import add, sub


def test_add_is_pinned_by_one_test():
    assert add(2, 3) == 5


def test_sub_is_pinned_here():
    assert sub(5, 3) == 2


def test_sub_is_pinned_again_here():
    assert sub(5, 3) == 2


def test_a_constant_kills_nothing():
    assert 1 == 1
"""
_FILE = "tests/test_calc.py"
_UNRELATED = "def test_unrelated_to_the_change_and_failing():\n    raise AssertionError\n"


def _project(root: Path, head_files: dict[str, str]) -> Path:
    trunk = {"pyproject.toml": PYPROJECT, "src/calc.py": "VERSION = 1\n", "tests/test_unrelated.py": _UNRELATED}
    return feature_branch(root, trunk, head_files)


def _quiet() -> tuple[list[str], Callable[[str], None]]:
    seen: list[str] = []
    return seen, seen.append


@pytest.fixture(scope="module")
def measured(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, MutantTable]:
    repo = _project(tmp_path_factory.mktemp("tiny"), {"src/calc.py": _SOURCE, _FILE: _TESTS})
    _, announce = _quiet()
    run = MutantRun(ChangeSet.read(repo), Runners.of_this_interpreter(), timeout_seconds=900, announce=announce)
    return repo, run.measure()


@needs_mutmut
def test_the_measurement_records_which_tests_kill_which_source_mutants(measured: tuple[Path, MutantTable]) -> None:
    _, table = measured
    rows = {row.node: row for row in table.rows}

    assert table.engine == ENGINE
    assert not any("test_unrelated" in node for node in rows)
    assert rows[f"{_FILE}::test_add_is_pinned_by_one_test"].killed
    assert rows[f"{_FILE}::test_sub_is_pinned_here"].killed == rows[f"{_FILE}::test_sub_is_pinned_again_here"].killed
    assert rows[f"{_FILE}::test_a_constant_kills_nothing"].zero_kills


@needs_mutmut
def test_the_duplicate_pair_is_pinned_by_each_other_the_constant_kills_nothing_and_the_unique_test_is_kept(
    measured: tuple[Path, MutantTable],
) -> None:
    repo, table = measured

    listed = listings(table.rows, sorted(ChangeSet.read(repo).added), justified=set())

    assert listed == [
        Listing(f"{_FILE}::test_a_constant_kills_nothing", Reason.KILLS_NOTHING),
        Listing(f"{_FILE}::test_sub_is_pinned_again_here", Reason.PINNED, (f"{_FILE}::test_sub_is_pinned_here",)),
        Listing(f"{_FILE}::test_sub_is_pinned_here", Reason.PINNED, (f"{_FILE}::test_sub_is_pinned_again_here",)),
    ]


def test_after_the_duplicate_is_deleted_the_rows_are_reused_without_a_mutation_run(tmp_path: Path) -> None:
    repo = _project(tmp_path / "tiny", {"src/calc.py": _SOURCE, _FILE: _TESTS})
    earlier = ChangeSet.read(repo)
    rows = tuple(
        KillRow(
            node,
            ("m1",) if "add" in node else ("m2",) if "sub" in node else (),
            () if "a_const" not in node else ("m1",),
            (),
            (),
        )
        for node in sorted(earlier.pool)
    )
    MutantTable(earlier.head, earlier.base, ENGINE, rows, earlier.pool, earlier.blobs).write(repo)
    commit(repo, {_FILE: _TESTS.replace("def test_sub_is_pinned_again_here():\n    assert sub(5, 3) == 2\n\n\n", "")})
    seen, announce = _quiet()

    table = MutantRun(ChangeSet.read(repo), Runners(("false",), ("false",)), announce=announce).measure()

    assert f"{_FILE}::test_sub_is_pinned_again_here" not in {row.node for row in table.rows}
    assert any("no mutation run needed" in message for message in seen)
    assert table.head == git(repo, "rev-parse", "HEAD")
    assert listings(table.rows, [f"{_FILE}::test_sub_is_pinned_here"], justified=set()) == []


def test_an_edited_test_is_not_carried_forward(tmp_path: Path) -> None:
    repo = _project(tmp_path / "tiny", {"src/calc.py": _SOURCE, _FILE: _TESTS})
    earlier = ChangeSet.read(repo)
    rows = tuple(KillRow(node, ("m1",), (), (), ()) for node in sorted(earlier.pool))
    MutantTable(earlier.head, earlier.base, ENGINE, rows, earlier.pool, earlier.blobs).write(repo)
    commit(repo, {_FILE: _TESTS.replace("add(2, 3) == 5", "add(4, 3) == 7")})
    seen, announce = _quiet()

    table = MutantRun(ChangeSet.read(repo), Runners(("false",), ("false",)), announce=announce).measure()

    assert not any("no mutation run needed" in message for message in seen)
    assert all(not row.measured for row in table.rows)


def test_a_test_only_change_with_no_source_is_unmeasured_not_green(tmp_path: Path) -> None:
    repo = _project(tmp_path / "tiny", {_FILE: _TESTS})

    table = MutantRun(ChangeSet.read(repo), Runners.of_this_interpreter(), announce=lambda _: None).measure()

    assert all(not row.measured for row in table.rows)
    assert {entry.reason for entry in listings(table.rows, sorted(ChangeSet.read(repo).added), justified=set())} == {
        Reason.UNMEASURED
    }


def test_a_second_measure_in_the_same_checkout_is_refused_by_the_lock(tmp_path: Path) -> None:
    repo = _project(tmp_path / "tiny", {"src/calc.py": _SOURCE, _FILE: _TESTS})
    lock = store_path(repo, "measure.lock")
    lock.parent.mkdir(parents=True, exist_ok=True)

    with lock.open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        with pytest.raises(MeasureError, match="another mutant-table measure"):
            MutantRun(ChangeSet.read(repo), Runners(("false",), ("false",)), announce=lambda _: None).measure()


def test_a_mutmut_run_that_checked_nothing_fails_loud_with_what_it_said(tmp_path: Path) -> None:
    repo = _project(tmp_path / "tiny", {"src/calc.py": _SOURCE, _FILE: _TESTS})
    aborted = "print('calc.x_add__mutmut_1: not checked')"
    runners = Runners((sys.executable, "-c", aborted), (sys.executable, "-m", "pytest"))

    with pytest.raises(MeasureError, match=r"(?s)1 mutant\(s\) unchecked.*calc\.x_add__mutmut_1: not checked"):
        MutantRun(ChangeSet.read(repo), runners, announce=lambda _: None).measure()


def test_the_mutation_run_keeps_the_callers_worker_lease_cap_and_options_and_drops_its_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FACTORY_PYTEST_WORKER_LEASE", "/pool/pytest-worker-slots:1")
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "3")
    monkeypatch.setenv("PYTEST_ADDOPTS", "-q")
    monkeypatch.setenv("DJANGO_SETTINGS_MODULE", "teatree.settings")
    repo = _project(tmp_path / "tiny", {"src/calc.py": _SOURCE, _FILE: _TESTS})
    reports = (
        "import os; names = 'FACTORY_PYTEST_WORKER_LEASE PYTEST_XDIST_AUTO_NUM_WORKERS PYTEST_ADDOPTS "
        "DJANGO_SETTINGS_MODULE'.split(); print('seen', [os.environ.get(name) for name in names]); "
        "print('calc.x_add__mutmut_1: not checked')"
    )
    runners = Runners((sys.executable, "-c", reports), (sys.executable, "-m", "pytest"))

    with pytest.raises(MeasureError, match=re.escape("seen ['/pool/pytest-worker-slots:1', '3', '-q', None]")):
        MutantRun(ChangeSet.read(repo), runners, announce=lambda _: None).measure()


def test_the_mutmut_config_mutates_the_changed_source_and_selects_the_pool(tmp_path: Path) -> None:
    repo = _project(tmp_path / "tiny", {"src/calc.py": _SOURCE, _FILE: _TESTS})

    config = mutmut_config(ChangeSet.read(repo))

    assert "paths_to_mutate =\n    src/calc.py" in config
    assert "tests_dir" not in config
    assert "pytest_add_cli_args_test_selection =\n    tests/test_calc.py" in config
    assert "-p\n    t3_kill_recorder" in config
