"""An expedite ends with its work, so a caller that ignores a ticket and saves only some fields saves its state."""

import ast
from pathlib import Path

from tests.conformance._src_tree import python_files

SRC = Path(__file__).resolve().parents[2] / "src"
ELSEWHERE_KNOWN_TO_SAVE_PARTIALLY = "teatree/core/factory/parked_ticket_decision.py"


def _ignore_callers_that_leave_the_state_unsaved(root: Path) -> tuple[set[str], list[str]]:
    callers: set[str] = set()
    unsaved: list[str] = []
    for path in python_files(root):
        for function in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(function, ast.FunctionDef):
                continue
            calls = [node for node in ast.walk(function) if isinstance(node, ast.Call)]
            if not any(isinstance(call.func, ast.Attribute) and call.func.attr == "ignore" for call in calls):
                continue
            callers.add(str(path.relative_to(root)))
            for call in calls:
                fields = next((kw.value for kw in call.keywords if kw.arg == "update_fields"), None)
                if isinstance(fields, ast.List) and "state" not in {ast.literal_eval(item) for item in fields.elts}:
                    unsaved.append(f"{path.relative_to(root)}:{call.lineno}")
    return callers, unsaved


def test_every_caller_that_ignores_a_ticket_and_saves_some_fields_saves_its_state() -> None:
    callers, unsaved = _ignore_callers_that_leave_the_state_unsaved(SRC)

    assert ELSEWHERE_KNOWN_TO_SAVE_PARTIALLY in callers
    assert unsaved == []


def test_the_scan_sees_a_caller_that_leaves_the_state_unsaved(tmp_path: Path) -> None:
    (tmp_path / "second.py").write_text(
        "def retire(ticket):\n    ticket.ignore()\n    ticket.save(update_fields=['extra'])\n",
        encoding="utf-8",
    )

    assert _ignore_callers_that_leave_the_state_unsaved(tmp_path) == ({"second.py"}, ["second.py:3"])
