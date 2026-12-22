"""A ticket's open merge requests are ``PullRequestQuerySet.open_of``: its live rows, never the URL it is keyed on."""

import ast
from collections.abc import Iterator

from tests.conformance._src_tree import every_src_module

HOME = ("teatree/core/models/pull_request.py", "open_of")
#: Places that still spell a ticket's live rows inline; route one through the home and drop it here, never add one.
INLINE = frozenset(
    {
        ("teatree/agents/dispatch_preflight.py", "_open_review_findings_lines"),
        ("teatree/core/admission_priority.py", "_live_prs"),
        ("teatree/core/answering/owner_grant_scope.py", "_live_merge_requests"),
        ("teatree/core/factory/parked_tickets.py", "_aged_parked_queryset"),
        ("teatree/core/gates/owner_merge_evidence.py", "owner_merger_login"),
        ("teatree/core/intake/budget.py", "ticket_progressing"),
        ("teatree/core/management/commands/_note_commands.py", "pr_description"),
        ("teatree/core/models/implemented_issue_marker.py", "_has_open_pr"),
        ("teatree/core/models/question_subject.py", "blocks_a_merge"),
        ("teatree/core/models/self_review.py", "held_for_rework"),
        ("teatree/core/review/self_review_note.py", "publish_after_open"),
        ("teatree/core/worktree/ticket_branch.py", "_held_by_an_approval"),
        ("teatree/merge_gates/ci_testing_evidence.py", "ci_testing_result"),
        ("teatree/owner_asks/stall.py", "_merge_request_pipeline_running"),
        ("teatree/started_tickets/merge_request_heads.py", "_open_heads"),
        ("teatree/started_tickets/push_job.py", "_look_at_landed_push"),
        ("teatree/started_tickets/verdict.py", "_review_verdict"),
    }
)
CHECKOUTS = "teatree/core/models/ticket_checkouts.py"
TASK_RELEVANCE = "teatree/core/factory/task_relevance.py"
PLAN_CHECK = "teatree/core/models/plan_decision.py"
FIX_ROUND_ROUTING = ("teatree/loop/persistence.py", "get_or_create_ticket")
_MERGE_REQUEST_READS = frozenset({"PullRequest", "RedMrFixAttempt", "open_of", "live", "has_open_merge_request"})


def _module(path: str) -> ast.Module:
    return next(tree for name, tree in every_src_module() if name == path)


def _functions() -> Iterator[tuple[str, ast.FunctionDef | ast.AsyncFunctionDef]]:
    for path, tree in every_src_module():
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                yield path, node


def _is_call_to(node: ast.AST, name: str) -> bool:
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == name


def _chain_of(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> ast.AST:
    while (parent := parents.get(node)) is not None and (
        (isinstance(parent, ast.Attribute) and parent.value is node)
        or (isinstance(parent, ast.Call) and parent.func is node)
    ):
        node = parent
    return node


def _names_a_ticket(node: ast.AST) -> bool:
    return (_is_call_to(node, "filter") and any(kw.arg in {"ticket", "ticket_id"} for kw in node.keywords)) or (
        isinstance(node, ast.Attribute) and node.attr == "pull_requests"
    )


def _composes_a_tickets_live_rows(function: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    parents = {child: parent for parent in ast.walk(function) for child in ast.iter_child_nodes(parent)}
    return any(
        _is_call_to(node, "live") and any(_names_a_ticket(part) for part in ast.walk(_chain_of(node, parents)))
        for node in ast.walk(function)
    )


def _names(node: ast.AST) -> set[str]:
    return {
        part.id if isinstance(part, ast.Name) else part.attr
        for part in ast.walk(node)
        if isinstance(part, ast.Name | ast.Attribute)
    }


def test_no_new_place_spells_a_tickets_open_merge_requests_inline() -> None:
    composers = {(path, function.name) for path, function in _functions() if _composes_a_tickets_live_rows(function)}

    assert composers == {HOME, *INLINE}


def test_the_e2e_route_and_task_relevance_read_the_home() -> None:
    e2e = {f.name: f for path, f in _functions() if path == CHECKOUTS}
    relevance = _module(TASK_RELEVANCE)

    assert "open_of" in _names(e2e["open_merge_requests"])
    assert "open_merge_requests" in _names(e2e["has_open_merge_request"])
    assert {"open_of", "has_open_merge_request"} <= _names(relevance)
    assert not any(_is_call_to(node, "live") for node in ast.walk(relevance))


def test_the_plan_check_and_the_fix_round_routing_read_no_merge_request() -> None:
    routing = next(f for path, f in _functions() if (path, f.name) == FIX_ROUND_ROUTING)

    assert not _MERGE_REQUEST_READS & _names(_module(PLAN_CHECK))
    assert not (_MERGE_REQUEST_READS | {"admits_implementing"}) & (_names(routing) - {"PullRequest"})
