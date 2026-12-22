"""The green check on a review request is placed and taken off in one place, from a fresh forge read."""

import ast
from pathlib import Path

from teatree.loop.review_done_reactions import REVIEW_DONE_EMOJIS
from teatree.types import APPROVAL_CHECK_EMOJI, DEFAULT_TRANSITION_EMOJIS
from tests.conformance._src_tree import relative_modules, walk_nodes

SRC = Path(__file__).resolve().parents[2] / "src"
HOME = "teatree/loop/scanners/slack_broadcast_connect.py"
SPELLED_FOR_OTHER_MEANINGS = {
    "teatree/types.py",
    "teatree/cli/slack/setup.py",
    "teatree/cli/slack/listen.py",
    "teatree/loop/scanners/askuserquestion_reply.py",
    "teatree/loop/slack_answer/vocabulary.py",
}
GUARDS_AGAINST_IT = {
    "teatree/backends/slack/reactions.py",
    "teatree/core/publishing/reaction_claims.py",
    "teatree/core/review/review_flow.py",
}
THRESHOLD_HOME = "teatree/core/backend_protocols.py"
THRESHOLD_FOR_OTHER_DECISIONS = {
    "teatree/backends/gitlab/client.py",
    "teatree/core/review/pr_next_action.py",
    "teatree/loop/scanners/gitlab_approvals.py",
    "teatree/loop/scanners/mr_triage_scan.py",
    "teatree/approvals/colleague_approval.py",
    "teatree/merge_gates/merge_guard_live.py",
}


def _spelling_the_literal(root: Path) -> set[str]:
    return {
        name
        for name, tree in relative_modules(root).items()
        if any(isinstance(node, ast.Constant) and node.value == APPROVAL_CHECK_EMOJI for node in walk_nodes(tree))
    }


def _naming_the_constant(root: Path) -> set[str]:
    return {
        name
        for name, tree in relative_modules(root).items()
        if any(
            isinstance(node, ast.Name | ast.alias)
            and "APPROVAL_CHECK_EMOJI" in {getattr(node, "id", None), getattr(node, "name", None)}
            for node in walk_nodes(tree)
        )
    } - {"teatree/types.py"}


def compares_approvals_left(tree: ast.AST) -> bool:
    return any(
        isinstance(compare, ast.Compare)
        and any(
            (isinstance(node, ast.Constant) and node.value == "approvals_left")
            or (isinstance(node, ast.Name) and node.id == "approvals_left")
            for node in ast.walk(compare)
        )
        for compare in walk_nodes(tree)
    )


def _comparing_approvals_left(root: Path) -> set[str]:
    return {name for name, tree in relative_modules(root).items() if compares_approvals_left(tree)}


def test_no_review_done_or_transition_reaction_carries_the_check() -> None:
    assert APPROVAL_CHECK_EMOJI not in REVIEW_DONE_EMOJIS
    assert APPROVAL_CHECK_EMOJI not in DEFAULT_TRANSITION_EMOJIS.values()


def test_only_the_home_reacts_with_the_check() -> None:
    assert _spelling_the_literal(SRC) <= SPELLED_FOR_OTHER_MEANINGS
    assert _naming_the_constant(SRC) == {HOME, *GUARDS_AGAINST_IT}


def test_the_approval_threshold_that_feeds_the_check_has_one_home() -> None:
    assert _comparing_approvals_left(SRC) <= {THRESHOLD_HOME, *THRESHOLD_FOR_OTHER_DECISIONS}


def _callers_and_definers(root: Path, name: str) -> tuple[set[str], set[str]]:
    callers, definers = set(), set()
    for module, tree in relative_modules(root).items():
        for node in walk_nodes(tree):
            if isinstance(node, ast.FunctionDef) and node.name == name:
                definers.add(module)
            elif isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", None)) == name:
                callers.add(module)
    return callers, definers


def test_the_reactor_and_the_scanner_ask_one_predicate_whether_a_check_is_owed() -> None:
    callers, definers = _callers_and_definers(SRC, "approval_check_settled")

    assert definers == {HOME}
    assert callers == {HOME, "teatree/loop/scanners/slack_broadcasts.py"}
    assert _callers_and_definers(SRC, "approval_check_in_place") == ({HOME}, {HOME})


def test_the_scan_sees_a_second_home(tmp_path: Path) -> None:
    (tmp_path / "planted.py").write_text(
        'from teatree.types import APPROVAL_CHECK_EMOJI\nreact(emoji="white_check_mark")\n'
        'ok = s["approvals_left"] == 0\n',
        encoding="utf-8",
    )

    found = (_spelling_the_literal(tmp_path), _naming_the_constant(tmp_path), _comparing_approvals_left(tmp_path))
    assert found == ({"planted.py"}, {"planted.py"}, {"planted.py"})
