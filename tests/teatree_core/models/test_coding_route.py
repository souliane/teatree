"""The transitions a coding completion takes, and so the states coding acts in, have one home."""

import ast
from pathlib import Path

import teatree
from teatree.core.models.coding_route import CODING_TRANSITIONS

_SRC = Path(teatree.__file__).parent
_HOME = "core/models/coding_route.py"
_CODING = set(CODING_TRANSITIONS)
_DISTINCT = _CODING - {"code"}
_GUARDS = {
    "core/models/task_phase_disposition.py": "advance_coded_ticket",
    "core/models/task_enqueue.py": "phase_eligible",
}


def _strings(node: ast.AST) -> set[str]:
    return {item.value for item in ast.walk(node) if isinstance(item, ast.Constant) and isinstance(item.value, str)}


def _lists_the_coding_transitions(tree: ast.Module) -> bool:
    """A collection of coding transitions and nothing else; the list of every transition is another concept."""
    return any(
        isinstance(node, ast.Tuple | ast.List | ast.Set | ast.Dict)
        and (names := _strings(node)) <= _CODING
        and len(names & _DISTINCT) >= 2
        for node in ast.walk(tree)
    )


def _spellings_in(function: ast.FunctionDef) -> list[str]:
    """A ticket state, or a coding transition's source states, read by hand inside *function*."""
    return [
        f"{function.name}:{node.lineno}"
        for node in ast.walk(function)
        if (isinstance(node, ast.Attribute) and ast.unparse(node.value).endswith("State"))
        or (
            isinstance(node, ast.Call)
            and ast.unparse(node.func).endswith(("transition_sources", "transition_source_states"))
            and _strings(node) & _CODING
        )
    ]


def test_the_coding_transitions_are_listed_only_in_their_home() -> None:
    listed = {
        path.relative_to(_SRC).as_posix()
        for path in sorted(_SRC.rglob("*.py"))
        if _lists_the_coding_transitions(ast.parse(path.read_text(encoding="utf-8")))
    }

    assert listed == {_HOME}


def test_the_coding_advance_and_eligibility_spell_no_coding_state_of_their_own() -> None:
    spelled = [
        spelling
        for module, name in _GUARDS.items()
        for node in ast.parse((_SRC / module).read_text(encoding="utf-8")).body
        if isinstance(node, ast.FunctionDef) and node.name == name
        for spelling in _spellings_in(node)
    ]

    assert spelled == []


def test_the_pin_sees_a_second_listing_and_a_hand_spelled_state() -> None:
    assert _lists_the_coding_transitions(ast.parse('NAMES = ("code_direct", "address_self_review")'))
    guard = ast.parse("def advance_coded_ticket(ticket):\n    return ticket.state == Ticket.State.TESTED").body[0]
    assert isinstance(guard, ast.FunctionDef)
    assert _spellings_in(guard) == ["advance_coded_ticket:2"]
