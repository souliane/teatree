# test-path: cross-cutting — the mutant table's injected plugins, found through their home in teatree.quality
import importlib.util
import tomllib
from pathlib import Path
from types import ModuleType
from unittest.mock import patch

import pytest

from teatree.quality.mutation_plugins import INJECTED_PLUGINS_DIR
from tests._mutant_table_kit import needs_mutmut


def _load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(f"scratch_{name}", INJECTED_PLUGINS_DIR / f"{name}.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _report(nodeid: str, when: str, outcome: str) -> pytest.TestReport:
    return pytest.TestReport(nodeid, ("f.py", 0, "t"), {}, outcome, None, when)


@pytest.fixture
def kill_log(tmp_path: Path) -> Path:
    return tmp_path / "kills.log"


def _lines(kill_log: Path) -> list[str]:
    return kill_log.read_text(encoding="utf-8").splitlines() if kill_log.exists() else []


@needs_mutmut
def test_a_failing_test_is_attributed_to_the_mutant_under_test_with_the_mutant_prefix_and_params_stripped(
    kill_log: Path,
) -> None:
    with patch.dict("os.environ", {"FACTORY_KILL_LOG": str(kill_log), "MUTANT_UNDER_TEST": "calc.x_add__mutmut_1"}):
        _load("t3_kill_recorder").pytest_runtest_logreport(
            _report("mutants/tests/t.py::T::test_a[1-2]", "call", "failed")
        )

    assert _lines(kill_log) == ["ran\ttests/t.py::T::test_a", "calc.x_add__mutmut_1\ttests/t.py::T::test_a"]


@needs_mutmut
@pytest.mark.parametrize("phase", ["stats", "fail", ""])
def test_a_failure_outside_a_mutant_run_is_seen_but_never_a_kill(kill_log: Path, phase: str) -> None:
    with patch.dict("os.environ", {"FACTORY_KILL_LOG": str(kill_log), "MUTANT_UNDER_TEST": phase}):
        _load("t3_kill_recorder").pytest_runtest_logreport(_report("tests/t.py::test_a", "call", "failed"))

    assert _lines(kill_log) == ["ran\ttests/t.py::test_a"]


@needs_mutmut
def test_a_setup_error_under_a_mutant_is_a_kill_and_a_passing_setup_or_a_skip_is_nothing(kill_log: Path) -> None:
    with patch.dict("os.environ", {"FACTORY_KILL_LOG": str(kill_log), "FACTORY_MUTANT_LABEL": "patch:0900-x"}):
        recorder = _load("t3_kill_recorder")
        recorder.pytest_runtest_logreport(_report("tests/t.py::test_a", "setup", "failed"))
        recorder.pytest_runtest_logreport(_report("tests/t.py::test_b", "setup", "passed"))
        recorder.pytest_runtest_logreport(_report("tests/t.py::test_c", "call", "skipped"))

    assert _lines(kill_log) == ["ran\ttests/t.py::test_a", "patch:0900-x\ttests/t.py::test_a"]


@needs_mutmut
def test_a_passing_call_is_seen_as_run(kill_log: Path) -> None:
    with patch.dict("os.environ", {"FACTORY_KILL_LOG": str(kill_log), "FACTORY_MUTANT_LABEL": "patch:0900-x"}):
        _load("t3_kill_recorder").pytest_runtest_logreport(_report("tests/t.py::test_a", "call", "passed"))

    assert _lines(kill_log) == ["ran\ttests/t.py::test_a"]


def test_a_ci_shard_installs_the_mutation_group_these_tests_need() -> None:
    groups = tomllib.loads((Path(__file__).resolve().parents[2] / "pyproject.toml").read_text(encoding="utf-8"))

    assert {"include-group": "mutation"} in groups["dependency-groups"]["shard"]
