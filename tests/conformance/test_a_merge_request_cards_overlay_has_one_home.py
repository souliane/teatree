"""A merge request's recording rows are read in one place, and a card takes the request's overlay from one home."""

import ast
from collections.abc import Callable

from tests.conformance._src_tree import every_src_module

ROW_HOMES = frozenset({"recording_rows", "recorded_row"})
HOME = ("teatree/core/models/owner_card_recording.py", "_request_overlay")
ROUTED = frozenset(
    {
        ("teatree/core/models/pull_request.py", "owning_ticket"),
        HOME,
        ("teatree/core/factory/pending_pr_health.py", "held_review_thread_signals"),
        ("teatree/core/merge/head_overlap.py", "record_published_round"),
        ("teatree/cli/review/operator_target.py", "_matching_ticket"),
        ("teatree/loop/manual_pr_reconcile.py", "_reconcile_one"),
    }
)
#: Reads the overlay off ``owning_ticket``, whose recorded-links fallback a merge request opened by hand still needs.
OWNER_OVERLAY_READERS = frozenset({("teatree/loop/own_mr_adoption.py", "take_our_merge_request")})


def _functions() -> list[tuple[str, ast.FunctionDef | ast.AsyncFunctionDef]]:
    return [
        (path, node)
        for path, tree in every_src_module()
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
    ]


def _calls(node: ast.AST, names: frozenset[str]) -> bool:
    return any(
        isinstance(part, ast.Call) and isinstance(part.func, ast.Attribute) and part.func.attr in names
        for part in ast.walk(node)
    )


def _chain_root(node: ast.AST) -> ast.AST:
    while isinstance(node, ast.Attribute | ast.Call | ast.Subscript):
        node = node.func if isinstance(node, ast.Call) else node.value
    return node


def _is_row_lookup(node: ast.AST) -> bool:
    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
        return False
    on_rows = isinstance(root := _chain_root(node), ast.Name) and root.id == "PullRequest"
    by_url = node.func.attr == "filter" and any(keyword.arg in {"url", "url__iexact"} for keyword in node.keywords)
    return node.func.attr == "of_request" or (on_rows and (node.func.attr == "for_pr" or by_url))


def _holds(node: ast.AST, lookup: Callable[[ast.AST], bool]) -> bool:
    return any(lookup(part) for part in ast.walk(node))


def _bound_to(function: ast.AST, lookup: Callable[[ast.AST], bool]) -> set[str]:
    bound: set[str] = set()
    for node in ast.walk(function):
        if isinstance(node, ast.Assign) and _holds(node.value, lookup):
            bound |= {target.id for target in node.targets if isinstance(target, ast.Name)}
        elif isinstance(node, ast.NamedExpr) and _holds(node.value, lookup):
            bound.add(node.target.id)
        elif isinstance(node, ast.For | ast.comprehension) and _holds(node.iter, lookup):
            bound |= {node.target.id} if isinstance(node.target, ast.Name) else set()
    return bound


def _reads_a_rows_ticket(function: ast.AST) -> bool:
    rows = _bound_to(function, _is_row_lookup)

    def off_a_row(node: ast.AST) -> bool:
        return (isinstance(node, ast.Name) and node.id in rows) or _holds(node, _is_row_lookup)

    tickets = any(
        isinstance(node, ast.Attribute) and node.attr == "ticket" and off_a_row(node.value)
        for node in ast.walk(function)
    )
    return tickets or any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in {"values", "values_list"}
        and _holds(node.func.value, _is_row_lookup)
        and any(isinstance(arg, ast.Constant) and str(arg.value).startswith("ticket__") for arg in node.args)
        for node in ast.walk(function)
    )


def _is_any_row_lookup(node: ast.AST) -> bool:
    homes = isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in ROW_HOMES
    return homes or _is_row_lookup(node)


def _is_owner_lookup(node: ast.AST) -> bool:
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "owning_ticket"


def _a_rows_ticket(node: ast.AST, rows: set[str]) -> bool:
    off_a_name = isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in rows
    return (
        isinstance(node, ast.Attribute) and node.attr == "ticket" and (off_a_name or _holds(node, _is_any_row_lookup))
    )


def _reads_a_looked_up_overlay(function: ast.AST) -> bool:
    rows = _bound_to(function, _is_any_row_lookup)
    tickets = _bound_to(function, _is_owner_lookup) | {
        target.id
        for node in ast.walk(function)
        if isinstance(node, ast.Assign) and _a_rows_ticket(node.value, rows)
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    for node in ast.walk(function):
        if isinstance(node, ast.Attribute) and node.attr == "overlay":
            base = node.value
            if _a_rows_ticket(base, rows) or (isinstance(base, ast.Name) and base.id in tickets):
                return True
            if _holds(base, _is_owner_lookup):
                return True
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in {"values", "values_list"}
            and _holds(node.func.value, _is_any_row_lookup)
            and any(isinstance(arg, ast.Constant) and arg.value == "ticket__overlay" for arg in node.args)
        ):
            return True
    return False


def test_no_place_reads_the_ticket_off_a_merge_requests_rows_by_itself() -> None:
    assert {(path, f.name) for path, f in _functions() if _reads_a_rows_ticket(f)} == set()


def test_the_places_that_need_a_merge_requests_recorded_row_read_it_from_the_home() -> None:
    functions = {(path, f.name): f for path, f in _functions()}

    assert {place for place in ROUTED if not _calls(functions[place], ROW_HOMES)} == set()
    assert _calls(functions["teatree/core/models/pull_request.py", "recorded_row"], frozenset({"recording_rows"}))


def test_only_the_home_and_the_owner_lookup_read_a_merge_request_tickets_overlay() -> None:
    readers = {(path, f.name) for path, f in _functions() if _reads_a_looked_up_overlay(f)}

    assert readers == {HOME, *OWNER_OVERLAY_READERS}


def test_a_card_with_no_waiting_task_takes_its_merge_requests_overlay_from_the_home() -> None:
    functions = {(path, f.name): f for path, f in _functions()}

    assert any(
        isinstance(node, ast.Name) and node.id == HOME[1] for node in ast.walk(functions[HOME[0], "with_card_overlay"])
    )
