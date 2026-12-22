"""No doctest collection imports the mutation run's injected plugins, which need the mutation group's mutmut."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from teatree.quality.affected_tests import SOURCE_DOCTEST_ARGS
from teatree.quality.changed_set import ChangedSet, ChangeEntry
from teatree.quality.mutation_plugins import INJECTED_PLUGINS_DIR
from teatree.quality.push_gate import WHOLE_TREE_DOCTEST, plan_push_gate, sweep_argv
from teatree.quality.pytest_resource_contract import nested_pytest_env

_REPO_ROOT = Path(__file__).resolve().parents[2]
_A_PLUGIN = INJECTED_PLUGINS_DIR.relative_to(_REPO_ROOT) / "t3_kill_recorder.py"


def _collect_without_mutmut(args: list[str], tmp_path: Path) -> subprocess.CompletedProcess[str]:
    blocked = tmp_path / "blocked" / "mutmut"
    blocked.mkdir(parents=True)
    (blocked / "__init__.py").write_text("raise ImportError('the mutation group is not installed')\n")
    paths = [str(blocked.parent), *filter(None, [os.environ.get("PYTHONPATH")])]
    return subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:tach", "-p", "no:cacheprovider", *args],
        cwd=_REPO_ROOT,
        env=nested_pytest_env(PYTHONPATH=os.pathsep.join(paths)),
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.timeout(300)
def test_the_first_shards_source_doctests_collect_without_the_mutation_group(tmp_path: Path) -> None:
    collected = _collect_without_mutmut(["--doctest-modules", *SOURCE_DOCTEST_ARGS], tmp_path)

    assert collected.returncode == 0, collected.stdout[-3000:] + collected.stderr[-2000:]


@pytest.mark.timeout(300)
def test_the_push_gates_whole_tree_sweep_collects_without_the_mutation_group(tmp_path: Path) -> None:
    argv = sweep_argv(_REPO_ROOT, (WHOLE_TREE_DOCTEST,))

    collected = _collect_without_mutmut(argv[argv.index("--doctest-modules") :], tmp_path)

    assert collected.returncode == 0, collected.stdout[-3000:] + collected.stderr[-2000:]


def test_a_scoped_push_gate_names_no_injected_plugin_as_a_doctest_target() -> None:
    module = Path("src/teatree/mutant_table/engine.py")
    changed = ChangedSet(
        entries=(ChangeEntry(status="M", path=str(_A_PLUGIN)), ChangeEntry(status="M", path=str(module))),
        base_ref="origin/main",
    )

    assert plan_push_gate(changed).doctest_targets == (module,)
