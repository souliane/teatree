"""Whoever pushes, a head reaches an open merge request only once the one review answer lets it."""

import ast
from pathlib import Path

from teatree.started_tickets import push_seam
from tests.conformance._src_tree import calling_sites

PUSH_EXECUTORS = {
    "teatree/core/forge_push.py": "push_branch, whose push seam holds a head no review passed",
    "teatree/core/push/fast_push.py": "the hand-off push, which keeps a session's work rather than delivering it",
}
REVIEW_ANSWER_READERS = {
    "teatree/core/management/commands/_ensure_pr_self_review.py": "before the merge request opens",
    "teatree/started_tickets/open_request_review.py": "on every push once it is open",
}


def test_every_push_executor_is_named_with_why_it_may_send_commits() -> None:
    assert set(calling_sites("push_judged")) == set(PUSH_EXECUTORS)


def test_the_push_seam_asks_about_the_review_before_any_other_check() -> None:
    tree = ast.parse(Path(push_seam.__file__).read_text(encoding="utf-8"))
    verdict = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "push_verdict")
    first_check = verdict.body[1]

    assert isinstance(first_check, ast.If)
    assert "review_verdict" in ast.unparse(first_check.test)


def test_whether_a_head_may_reach_its_merge_request_has_one_answer() -> None:
    assert set(calling_sites("review_owed_at")) == set(REVIEW_ANSWER_READERS)
    assert set(calling_sites("past_self_review")) == {"teatree/core/review/pushed_head_look.py"}
