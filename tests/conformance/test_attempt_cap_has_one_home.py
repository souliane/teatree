"""The per-phase attempt cap has one home: ``repair_loop.max_phase_iterations``."""

import ast
from pathlib import Path

from tests.conformance._src_tree import python_files

SRC = Path(__file__).resolve().parents[2] / "src"
CAP_HOME = "teatree/core/repair_loop.py"
LIFT_WRITER = "teatree/core/models/attempt_cap_lift.py"
SETTINGS = "teatree/settings.py"
EXTRA_DECLARATION = "teatree/core/models/types.py"
_CAP_NAMES = {"MAX_PHASE_ITERATIONS", "DEFAULT_MAX_PHASE_ITERATIONS"}
_LIFT_NAME = "ADMIN_LIFT_KEY"


def _spellers(root: Path, names: set[str]) -> set[str]:
    found = set()
    for path in python_files(root):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            spelled = getattr(node, "attr", None) or getattr(node, "id", None)
            constant = node.value if isinstance(node, ast.Constant) else None
            if spelled in names or constant in names:
                found.add(str(path.relative_to(root)))
    return found


def test_only_the_cap_home_reads_the_cap_setting() -> None:
    assert _spellers(SRC, _CAP_NAMES) - {SETTINGS} == {CAP_HOME}


def test_only_the_cap_home_and_the_guarded_writer_touch_the_lift() -> None:
    assert _spellers(SRC, {_LIFT_NAME, "admin_attempt_cap_lifts"}) == {CAP_HOME, LIFT_WRITER, EXTRA_DECLARATION}


def test_the_scan_sees_a_second_reader(tmp_path: Path) -> None:
    (tmp_path / "second.py").write_text("cap = getattr(settings, 'MAX_PHASE_ITERATIONS', 5)\n", encoding="utf-8")

    assert _spellers(tmp_path, _CAP_NAMES) == {"second.py"}
