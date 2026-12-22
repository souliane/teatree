"""A start card is raised by one function, for author tickets only, under one marker that the seat count covers."""

import ast
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast

from teatree.core.intake.ticket_start_approval import PREFIX
from teatree.core.models.ticket_start_record import StartCard
from teatree.types import START_TICKET_CARD
from tests.conformance._src_tree import SRC_DIR, src_modules

if TYPE_CHECKING:
    from teatree.core.models import Ticket

CARD_HOME = SRC_DIR / "core/intake/ticket_start_approval.py"
MARKER_USERS = frozenset(
    {
        "types.py",
        "core/answering/appliers.py",
        "core/intake/start_card_options.py",
        "core/intake/ticket_start_approval.py",
        "core/models/ticket_start_record.py",
    }
)


def _functions() -> dict[str, ast.FunctionDef]:
    tree = ast.parse(CARD_HOME.read_text(encoding="utf-8"))
    return {node.name: node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)}


def _callers_of(name: str, functions: dict[str, ast.FunctionDef]) -> set[str]:
    return {
        caller
        for caller, function in functions.items()
        if any(isinstance(call, ast.Call) and ast.unparse(call.func) == name for call in ast.walk(function))
    }


def test_one_function_raises_a_start_card_for_author_tickets_only_and_both_entry_points_ask_through_it() -> None:
    functions = _functions()

    assert _callers_of("ladder.ask", functions) == {"_record_start_card"}
    assert _callers_of("_record_start_card", functions) == {"_ask"}
    assert _callers_of("_ask", functions) == {"_ask_or_report"}
    assert _callers_of("_ask_or_report", functions) == {"sweep", "start_or_ask"}


def test_one_function_decides_whether_a_ticket_is_owed_a_start_card_inside_the_guarded_ask() -> None:
    functions = _functions()
    names_author = {name for name, function in functions.items() if "Ticket.Role.AUTHOR" in ast.unparse(function)}

    assert _callers_of("_due_for_start_decision", functions) == {"_ask"}
    assert _callers_of("_due", functions) == {"_due_for_start_decision"}
    assert _callers_of("ticket.is_conversation", functions) == {"_due_for_start_decision"}
    assert _callers_of("start_refusal", functions) == {"_ask", "_due_for_start_decision", "start_or_ask"}
    assert _callers_of("never_start", functions) == {
        "_due_for_start_decision",
        "_awaits_a_card",
        "_close_refused_issue",
    }
    assert _callers_of("_has_no_repository", functions) == {
        "pending_start_cards",
        "_out_of_the_factorys_hands",
        "_record_start_card",
        "_awaits_a_card",
    }
    assert _callers_of("_out_of_the_factorys_hands", functions) == {"_ask"}
    assert names_author == {"_due_for_start_decision"}


def test_every_ticket_start_card_is_built_by_one_function_under_the_marker_the_seat_count_covers() -> None:
    users = {
        path.relative_to(SRC_DIR).as_posix()
        for path, tree in src_modules()
        if any(isinstance(node, ast.Name) and node.id == "START_TICKET_CARD" for node in ast.walk(tree))
    }

    assert users == MARKER_USERS
    assert StartCard.marker(cast("Ticket", SimpleNamespace(pk=7))) == f"{START_TICKET_CARD}7:"
    assert START_TICKET_CARD.startswith(PREFIX)


def _defined_in(name: str) -> set[str]:
    return {
        path.relative_to(SRC_DIR).as_posix()
        for path, tree in src_modules()
        if any(isinstance(node, ast.FunctionDef) and node.name == name for node in ast.walk(tree))
    }


def _called_in(name: str) -> set[str]:
    return {
        path.relative_to(SRC_DIR).as_posix()
        for path, tree in src_modules()
        if any(isinstance(node, ast.Call) and ast.unparse(node.func).endswith(name) for node in ast.walk(tree))
    }


def test_a_persons_dismissal_of_a_start_card_stands_on_its_facts_through_the_one_dedup_home() -> None:
    functions = _functions()

    assert _defined_in("dismissed_by_a_person") == {"core/models/question_subject.py"}
    assert _defined_in("dismissal_stands") == {"core/models/question_repeat.py"}
    assert _called_in("dismissed_by_a_person") == {
        "core/models/question_subject.py",
        "core/models/question_repeat.py",
        "core/models/question_actions.py",
    }
    assert _called_in("dismissal_stands") == {"core/intake/ticket_start_approval.py"}
    assert _callers_of("dismissal_stands", functions) == {"_dismissed_on_the_same_facts"}
    assert _callers_of("_dismissed_on_the_same_facts", functions) == {"_checked", "_a_dismissal_stands"}
    assert _callers_of("_facts", functions) == {"_card", "_dismissed_on_the_same_facts"}
