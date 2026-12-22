"""Whether a ticket's work has started is answered in ``core/admission_priority.py`` alone, by ``started_ticket_q``."""

import ast
from pathlib import Path

from tests.conformance._src_tree import SRC_DIR, python_files

HOME = "core/admission_priority.py"
_SIGNALS = frozenset({"WORK_STARTED", "PlanArtifact"})


def _admission_modules_reading_the_signals(root: Path) -> set[str]:
    found = set()
    for path in python_files(root):
        relative = path.relative_to(root).as_posix()
        if "admission" not in relative:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        names = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
        constants = {node.value for node in ast.walk(tree) if isinstance(node, ast.Constant)}
        if _SIGNALS & (names | constants):
            found.add(relative)
    return found


def test_no_second_admission_module_reads_whether_a_ticket_started() -> None:
    assert _admission_modules_reading_the_signals(SRC_DIR) == {HOME}


def test_the_keep_the_seat_rule_asks_the_home() -> None:
    source = (SRC_DIR / "core" / "admission_in_flight.py").read_text(encoding="utf-8")

    assert "started_ticket_q()" in source


def test_a_second_reading_is_seen(tmp_path: Path) -> None:
    (tmp_path / "core").mkdir()
    (tmp_path / "core" / "admission_other.py").write_text("began = state != Ticket.State.WORK_STARTED\n")

    assert _admission_modules_reading_the_signals(tmp_path) == {"core/admission_other.py"}
