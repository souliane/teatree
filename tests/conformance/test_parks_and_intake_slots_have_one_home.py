"""An operational park is released in one place, and what fills an intake slot is decided in one place."""

import ast

from tests._factory_owned import SRC_ROOT, instance_sources

_FACTORY = SRC_ROOT
_STARTED = _FACTORY / "started_tickets"


def _trees() -> dict[str, ast.Module]:
    return {str(path.relative_to(_FACTORY)): ast.parse(path.read_text()) for path in instance_sources()}


def _defining(name: str) -> set[str]:
    return {
        module
        for module, tree in _trees().items()
        if any(isinstance(node, ast.FunctionDef) and node.name == name for node in ast.walk(tree))
    }


def _calling(name: str) -> set[str]:
    return {
        module
        for module, tree in _trees().items()
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and getattr(node.func, "attr", getattr(node.func, "id", "")) == name
    }


def _closing_recovery_cards() -> set[str]:
    return {module for module in _calling("end_block") if "RECOVERY_MARKER_PREFIX" in (_FACTORY / module).read_text()}


def test_a_park_has_one_release() -> None:
    assert _defining("unpark") == {"started_tickets/parks.py"}
    assert _closing_recovery_cards() == {"started_tickets/parks.py"}
    assert _calling("unpark") == {
        "started_tickets/parks.py",
        "started_tickets/push_answers.py",
        "started_tickets/waits.py",
    }


def test_whether_a_branch_is_published_is_read_in_the_release_home() -> None:
    assert _defining("published") == {"started_tickets/parks.py"}


def test_what_fills_an_intake_slot_has_one_definition_and_the_count_and_the_claims_both_ask_it() -> None:
    assert _defining("fills_a_slot") == {"started_tickets/intake.py"}
    callers = [
        function.name
        for function in ast.walk(ast.parse((_STARTED / "intake.py").read_text()))
        if isinstance(function, ast.FunctionDef)
        and any(
            isinstance(node, ast.Call) and getattr(node.func, "id", "") == "fills_a_slot" for node in ast.walk(function)
        )
    ]
    assert sorted(callers) == ["count", "parked_tickets"]
    assert _calling("ticket_progressing") == {"started_tickets/intake.py"}


def test_started_work_without_a_next_step_holds_intake_by_one_decision() -> None:
    assert _calling("IntakeAssessment") == {"started_tickets/intake.py"}
    deciders = [
        function.name
        for function in ast.walk(ast.parse((_STARTED / "intake.py").read_text()))
        if isinstance(function, ast.FunctionDef)
        and any(
            isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "unexplained"
            for node in ast.walk(function)
        )
    ]
    assert deciders == ["assess"]
