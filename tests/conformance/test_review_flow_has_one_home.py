"""One table decides a colleague-MR review's reactions, comments and approval; a second decider fails here."""

import ast

from tests.conformance._src_tree import calling_sites, every_src_module, walk_nodes

TABLE = "teatree/core/review/review_flow.py"
STATE = "teatree/core/review/review_flow_state.py"
ASKING = {
    "teatree/core/publishing/reaction_claims.py",
    "teatree/core/review/review_sweep.py",
    "teatree/loop/review_done_reactions.py",
    "teatree/loop/scanners/review_done_ack.py",
}
ASKING_AT_A_HEAD = {"teatree/approvals/owner_reviewer.py", "teatree/cli/review/operator_approval.py"}
RETIRED = {"DONE_EMOJIS", "done_reaction_emojis", "REQUIRED_BACKING", "own_note_at_head", "own_blockers_posted"}
COLLEAGUE_APPROVER = "teatree/approvals/owner_reviewer.py"
#: The one approval sender; the write guard lets the owner's own-login approval out only when the review gate marked it.
APPROVAL_SENDER = "teatree/backends/gitlab/merge_request_approval.py"


def _calling(name: str) -> set[str]:
    return set(calling_sites(name))


def _naming(names: set[str]) -> set[str]:
    return {
        module
        for module, tree in every_src_module()
        if any(
            names & {getattr(node, "id", None), getattr(node, "attr", None), getattr(node, "name", None)}
            for node in walk_nodes(tree)
        )
    }


def test_only_the_state_reader_asks_the_table() -> None:
    assert _calling("decide_review") == {STATE}
    assert _naming({"REVIEW_TABLE"}) == {TABLE}


def test_every_door_asks_the_one_reader() -> None:
    assert _calling("review_decision") == ASKING
    assert _calling("approval_review") == ASKING_AT_A_HEAD


def test_no_retired_decider_comes_back() -> None:
    assert _naming(RETIRED) == set()


def test_the_colleague_approver_does_not_judge_the_verdict_itself() -> None:
    assert COLLEAGUE_APPROVER not in _naming({"is_safe_to_approve_at", "is_merge_safe", "authorizing_verdict_at"})


SLACK_BACKEND = "teatree/backends/slack/"
REACTION_WIRE = {"add_reaction", "add_reaction_verified", "remove_reaction"}
#: A reaction or approval call that takes the caller's own choice of emoji or merge request.
ACTING_CALLS = {"react", "react_routed", "approve_colleague", "_approve_as_owner", *REACTION_WIRE}
COLLEAGUE_APPROVALS = {"approve_colleague", "_approve_as_owner"}
VERDICT_JUDGING = {
    "is_merge_safe",
    "stands_as_hold",
    "is_safe_to_approve_at",
    "speaking_verdict_at",
    "speaking_verdicts_at",
    "effective_state_at",
    "latest_for_pr",
    "unreconciled_holds_at",
    "authorizing_verdict_at",
    "passing_verdict_at",
}
FORGE_WRITER = ("teatree/forge_writer/", "teatree/forge_writes/", "teatree/cli/review/")
POSTED_HOME = "teatree/core/review/posted_threads.py"


def _calling_any(names: set[str]) -> set[str]:
    return {module for name in names for module in calling_sites(name)}


def _defining(name: str) -> set[str]:
    return {
        module
        for module, tree in every_src_module()
        if any(isinstance(node, ast.FunctionDef) and node.name == name for node in walk_nodes(tree))
    }


def _is_an_approve_segment(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.strip("/") == "approve"


def _builds_an_approve_route(tree: ast.Module) -> bool:
    """An f-string, a concatenation or a join that puts an ``approve`` path segment together."""
    built = (
        node
        for node in walk_nodes(tree)
        if isinstance(node, ast.JoinedStr)
        or (isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add | ast.Mod))
        or (isinstance(node, ast.Call) and getattr(node.func, "attr", None) in {"join", "format"})
    )
    return any(
        _is_an_approve_segment(part)
        or (isinstance(part, ast.Constant) and isinstance(part.value, str) and part.value.endswith("/approve"))
        for node in built
        for part in ast.walk(node)
    )


def test_the_reaction_wire_is_called_only_inside_the_slack_backend() -> None:
    assert {module for module in _calling_any(REACTION_WIRE) if not module.startswith(SLACK_BACKEND)} == set()


def test_a_module_that_reacts_or_approves_never_judges_a_verdict_itself() -> None:
    judging_and_acting = _calling_any(ACTING_CALLS) & _naming(VERDICT_JUDGING)

    assert judging_and_acting - _defining("approve_colleague") == set()


def test_a_colleague_approval_is_asked_of_the_flow_first() -> None:
    assert _calling_any(COLLEAGUE_APPROVALS) - _defining("approve_colleague") <= _calling("approval_review")


def test_only_the_colleague_approver_asks_for_a_colleague_approval() -> None:
    assert _calling_any({"approve_colleague"}) - _defining("approve_colleague") == {COLLEAGUE_APPROVER}


def test_only_the_colleague_approver_approves_a_recorded_review() -> None:
    assert _defining("approve_reviewed") == {COLLEAGUE_APPROVER}
    assert _calling("approve_reviewed") == {COLLEAGUE_APPROVER}


def test_only_the_forge_writer_and_the_one_approval_sender_build_an_approve_route() -> None:
    builders = {module for module, tree in every_src_module() if _builds_an_approve_route(tree)}

    assert {module for module in builders if not module.startswith(FORGE_WRITER)} == {APPROVAL_SENDER}


def test_only_the_posted_thread_home_decides_what_is_already_posted() -> None:
    reading_threads_itself = {
        module
        for module, tree in every_src_module()
        if module != POSTED_HOME
        and "PostedThread" in {getattr(node, "id", None) for node in walk_nodes(tree)}
        and {"is_open", "listed"} & {getattr(node, "attr", None) for node in walk_nodes(tree)}
    }

    assert reading_threads_itself == set()
