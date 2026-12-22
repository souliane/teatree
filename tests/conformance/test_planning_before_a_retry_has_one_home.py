"""A started ticket's own call to a planning mint before a retry has one home: ``retry_mints.plan_first``.

The FSM's route of an early unplanned ticket to planning (``schedule_implementing``) is the FSM's, not such a call.
"""

import ast
from pathlib import Path

from tests.conformance._src_tree import SRC_DIR, parsed_file, python_files

STARTED_TICKETS = SRC_DIR / "started_tickets"
HOME = ("retry_mints.py", "plan_first")
ADMIN_REPLAN = ("ladder.py", "_replan")
PHASE_SCHEDULERS = {("phases.py", "schedule"), ("phases.py", "_schedule_author")}
MINTS = frozenset({"create_phase_task", "mint_task"})


def _called(call: ast.Call) -> str:
    func = call.func
    if isinstance(func, ast.Call) and _called(func) == "get_resolver" and func.args:
        resolved = func.args[0]
        return resolved.value if isinstance(resolved, ast.Constant) and isinstance(resolved.value, str) else ""
    return func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""


def _may_mint_planning(node: ast.AST) -> bool:
    """A mint whose phase is not a literal other phase may mint planning."""
    if not isinstance(node, ast.Call):
        return False
    if _called(node) == "schedule_planning":
        return True
    phase = next((keyword.value for keyword in node.keywords if keyword.arg == "phase"), None)
    other_phase = isinstance(phase, ast.Constant) and phase.value != "planning"
    return _called(node) in MINTS and not other_phase


def _planning_minters(root: Path) -> set[tuple[str, str]]:
    return {
        (path.relative_to(root).as_posix(), function.name)
        for path in python_files(root)
        for function in ast.walk(parsed_file(path))
        if isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef)
        and any(_may_mint_planning(node) for node in ast.walk(function))
    }


def test_only_the_home_the_admins_replan_and_the_phase_schedulers_call_a_planning_mint() -> None:
    assert _planning_minters(STARTED_TICKETS) == {HOME, ADMIN_REPLAN, *PHASE_SCHEDULERS}


def test_the_scan_sees_a_planning_mint_called_by_name_attribute_or_resolver_and_no_other_phase(
    tmp_path: Path,
) -> None:
    (tmp_path / "second.py").write_text(
        "def by_name(ticket):\n"
        '    return create_phase_task(ticket, phase="planning", agent_id="planning", reason="")\n'
        "def by_attribute(ticket):\n"
        '    return phase_task_mint.mint_task(ticket, phase="planning", reason="", open_session=None)\n'
        "def by_variable(ticket, phase):\n"
        '    return create_phase_task(ticket, phase=phase, agent_id=phase, reason="")\n'
        "def by_constant(ticket):\n"
        '    return mint_task(ticket, phase=PLANNING, reason="", open_session=None)\n'
        "def by_resolver(ticket):\n"
        '    return get_resolver("mint_task")(ticket, phase="planning", reason="", open_session=None)\n'
        "def by_transition(ticket):\n"
        "    return ticket.schedule_planning()\n"
        "def coding(ticket):\n"
        '    return create_phase_task(ticket, phase="coding", agent_id="coding", reason="")\n',
        encoding="utf-8",
    )

    assert _planning_minters(tmp_path) == {
        ("second.py", name)
        for name in ("by_name", "by_attribute", "by_variable", "by_constant", "by_resolver", "by_transition")
    }
