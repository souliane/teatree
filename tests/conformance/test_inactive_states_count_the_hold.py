"""A literal set of ticket states that names IGNORED names ON_HOLD too, or says here why a hold is not in it.

A held ticket gets no card, task, mention or loop work, like an ignored one, but it is never torn down. The homes are
``Ticket.inactive_states()`` and ``Ticket.in_flight_excluded_states()``; a hand-written list beside them drifts, and so
does a set composed by hand from them that one of them already names.
"""

import ast
import operator
from collections import Counter
from collections.abc import Callable

from teatree.core.models import Ticket
from teatree.core.models.ticket_state_sets import TicketStateSetsModel
from tests.conformance._src_tree import every_src_module

_HOMES_MODULE = "teatree/core/models/ticket_state_sets.py"
_SET_OPERATORS: dict[type[ast.operator], Callable[[frozenset[str], frozenset[str]], frozenset[str]]] = {
    ast.BitOr: operator.or_,
    ast.Sub: operator.sub,
    ast.BitAnd: operator.and_,
}

#: Path under ``src`` -> (literals naming IGNORED without ON_HOLD, why a hold stays out of them).
WITHOUT_THE_HOLD: dict[str, tuple[int, str]] = {
    "teatree/core/models/ticket.py": (1, "_SETTLED_STATES is the terminal set; a hold is reversible"),
    "teatree/core/models/ticket_state_sets.py": (
        2,
        "marker_release_states() tears down and frees markers; a held ticket keeps its issue (issue_owning_states)",
    ),
    "teatree/core/factory/task_relevance.py": (2, "retiring a task is final; a held ticket's tasks wait for release"),
    "teatree/ticket_database/reclaim_disposition.py": (1, "a held ticket keeps its database"),
    "teatree/ticket_intake/factory_presence.py": (1, "a held ticket keeps its forge label until it is released"),
    "teatree/cli/doctor/checks_reconciliation.py": (1, "spend on abandoned work; a hold is not abandoned"),
    "teatree/core/review/held_head_round.py": (1, "the one exception an ignored ticket gets for a red pipeline"),
}


def _names_state(node: ast.expr, member: str) -> bool:
    if not isinstance(node, ast.Attribute) or node.attr != member:
        return False
    owner = node.value
    return (isinstance(owner, ast.Attribute) and owner.attr.endswith("State")) or (
        isinstance(owner, ast.Name) and owner.id.endswith("State")
    )


def _members(node: ast.AST) -> list[ast.expr]:
    if isinstance(node, ast.Set | ast.List | ast.Tuple):
        return node.elts
    if isinstance(node, ast.Dict):
        return [key for key in node.keys if key is not None]
    return []


def _lists_without_the_hold() -> Counter[str]:
    found: Counter[str] = Counter()
    for path, tree in every_src_module():
        if "/migrations/" in path:
            continue
        for node in ast.walk(tree):
            members = _members(node)
            if any(_names_state(member, "IGNORED") for member in members) and not any(
                _names_state(member, "ON_HOLD") for member in members
            ):
                found[path] += 1
    return found


def test_every_list_of_inactive_states_counts_the_hold_or_says_why_not() -> None:
    expected = {path: count for path, (count, _why) in WITHOUT_THE_HOLD.items()}
    assert dict(_lists_without_the_hold()) == expected


_HOMES = tuple(name for name in vars(TicketStateSetsModel) if name.endswith("_states"))


def _named_homes() -> dict[frozenset[str], str]:
    return {frozenset(getattr(Ticket, name)()): name for name in _HOMES}


def _names_a_ticket_state(node: ast.expr) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and isinstance(owner := node.value, ast.Attribute)
        and owner.attr == "State"
        and isinstance(owner.value, ast.Name)
        and owner.value.id in {"Ticket", "cls", "self", "ticket"}
        and hasattr(Ticket.State, node.attr)
    )


def _state_set(node: ast.expr) -> frozenset[str] | None:
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and not node.args:
        return frozenset(getattr(Ticket, node.func.attr)()) if node.func.attr in _HOMES else None
    if isinstance(node, ast.Set):
        members = [item.attr for item in node.elts if _names_a_ticket_state(item)]
        return (
            frozenset(getattr(Ticket.State, member) for member in members) if len(members) == len(node.elts) else None
        )
    if isinstance(node, ast.BinOp) and (combine := _SET_OPERATORS.get(type(node.op))) is not None:
        left, right = _state_set(node.left), _state_set(node.right)
        return None if left is None or right is None else combine(left, right)
    return None


def test_no_set_composed_by_hand_from_the_homes_is_one_a_home_already_names() -> None:
    homes = _named_homes()
    composed = sorted(
        f"{path}:{node.lineno} is {homes[found]}()"
        for path, tree in every_src_module()
        if path != _HOMES_MODULE
        for node in ast.walk(tree)
        if isinstance(node, ast.BinOp) and (found := _state_set(node)) is not None and found in homes
    )
    assert composed == []
