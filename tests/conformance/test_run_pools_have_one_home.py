"""Which runs take a large place is read in one module, and the run pools admission counts are built in one."""

import ast
from pathlib import Path

import pytest

from teatree.agent_sandbox import demand
from teatree.core import managers_admission
from tests.conformance._src_tree import resolved_modules

SRC = Path(__file__).resolve().parents[2] / "src"
POOLS = Path(managers_admission.__file__).resolve()
SETTING = Path(demand.__file__).resolve()
_HOMES = {"RunPlaces": POOLS, "RunPool": POOLS, "admission_pool": POOLS, "takes_a_large_place": SETTING}


def _strays(root: Path) -> list[str]:
    found = []
    for path, tree in resolved_modules(root):
        for node in ast.walk(tree):
            defined = node.name if isinstance(node, ast.FunctionDef | ast.ClassDef) else None
            if defined in _HOMES and path != _HOMES[defined]:
                found.append(f"{path}:{node.lineno}: {defined}")
            spelled = isinstance(node, ast.Constant) and node.value == demand.LARGE_PHASES_SETTING
            if spelled and path != SETTING:
                found.append(f"{path}:{node.lineno}: {demand.LARGE_PHASES_SETTING}")
    return found


def test_the_large_phases_and_the_run_pools_each_have_one_home() -> None:
    assert _strays(SRC) == []


@pytest.mark.parametrize(
    "source",
    [
        "class RunPlaces: ...",
        "def admission_pool(phase, measured): ...",
        "def takes_a_large_place(env): ...",
        'phases = os.environ.get("FACTORY_LARGE_RUN_PHASES", "")',
    ],
)
def test_the_scan_sees_a_second_home(tmp_path: Path, source: str) -> None:
    (tmp_path / "planted.py").write_text(source + "\n", encoding="utf-8")

    assert len(_strays(tmp_path)) == 1
