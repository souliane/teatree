"""``close_hold.ticket_hold`` alone decides whether a ticket keeps its issue open or its row from retiring.

Pinned three ways: the closers listed here call it, each with the kind (automatic or ordered) it is; no function
anywhere that retires a ticket or closes an issue reads any part of a ticket's liveness itself (``LIVENESS_READS``),
however a copy words its hold; and only the home spells the live-work hold and the hand action a hold needs.
"""

import ast

from tests.conformance._src_tree import every_src_module, spelling_sites

HOME = "teatree/core/issue_writes/close_hold.py"
#: The closers that apply the hold, the call that carries it, and whether that call passes ``automatic=True``.
#: ``retirement_hold`` is the automatic form by construction.
CLOSERS = {
    ("teatree/core/issue_hygiene.py", "close_with_rationale"): ("ticket_hold", False),
    ("teatree/core/management/commands/_close_commands.py", "bulk_close"): ("ticket_hold", False),
    ("teatree/loop/mechanical.py", "ignore_disposed_ticket"): ("retirement_hold", False),
    ("teatree/loop/scanners/board_reconcile_issue_close.py", "_retire"): ("retirement_hold", False),
    ("teatree/loop/mechanical.py", "close_dead_issue"): ("close_with_rationale", True),
}
RETIRING_CALLS = frozenset({"ignore", "close_issue", "close_with_rationale"})
#: What a copy of the hold reads: the composite, a session's liveness, a task's status, the lease, the expedite.
LIVENESS_READS = frozenset(
    {
        "has_active_work",
        *("sessions", "live", "ended_at"),
        *("active", "PENDING", "CLAIMED"),
        *("under_external_delivery", "live_lease_expiry", "live_external_delivery_q"),
        *("admin_expedited", "admin_expedited_ticket_ids", "due_now", "due_now_q", "is_due_now"),
    }
)


def _functions(tree: ast.Module) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    return [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)]


def _called(node: ast.AST) -> list[ast.Call]:
    return [call for call in ast.walk(node) if isinstance(call, ast.Call)]


def _call_name(call: ast.Call) -> str:
    func = call.func
    return func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""


def _passes_automatic(call: ast.Call) -> bool:
    return any(
        keyword.arg == "automatic" and isinstance(keyword.value, ast.Constant) and keyword.value.value is True
        for keyword in call.keywords
    )


def test_every_listed_closer_asks_the_home_as_the_kind_it_is() -> None:
    modules = dict(every_src_module())
    asked = {}
    for (path, name), (carrier, _automatic) in CLOSERS.items():
        [body] = [function for function in _functions(modules[path]) if function.name == name]
        calls = [call for call in _called(body) if _call_name(call) == carrier]
        asked[path, name] = (carrier if calls else "", bool(calls) and all(map(_passes_automatic, calls)))

    assert asked == CLOSERS


def test_no_function_that_retires_a_ticket_reads_its_liveness_itself() -> None:
    readers = []
    for path, tree in every_src_module():
        if path == HOME:
            continue
        for function in _functions(tree):
            calls = {_call_name(call) for call in _called(function)}
            reads = {node.attr for node in ast.walk(function) if isinstance(node, ast.Attribute)}
            if calls & RETIRING_CALLS and (calls | reads) & LIVENESS_READS:
                readers.append(f"{path}:{function.name}")

    assert readers == []


def test_only_the_home_words_the_live_work_hold_and_its_hand_remedy() -> None:
    wordings = ("has pending or claimed work", "ignore the ticket by hand")
    assert [spelling_sites(wording) for wording in wordings] == [[HOME], [HOME]]
