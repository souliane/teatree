"""The review-done reactions are placed, taken back and named in one place each; a second decider fails here."""

import ast
from collections.abc import Iterator
from pathlib import Path

from teatree.core.review.review_flow import EYES, QUESTION
from teatree.loop.review_done_reactions import REVIEW_DONE_EMOJIS
from tests.conformance._src_tree import relative_modules, walk_nodes

SRC = Path(__file__).resolve().parents[2] / "src"
HOME = "teatree/loop/review_done_reactions.py"
VOCABULARY = "teatree/core/colleague_actions.py"
APPROVAL_SYNC = "teatree/loop/scanners/slack_broadcast_connect.py"
UNDO_COMMANDS = {"teatree/core/management/commands/post.py", "teatree/mcp/services_slack.py"}


def _modules(root: Path) -> Iterator[tuple[str, ast.Module]]:
    return iter(relative_modules(root).items())


def _called_name(node: ast.Call) -> str | None:
    return getattr(node.func, "id", getattr(node.func, "attr", None))


def _callers(root: Path, name: str) -> set[str]:
    return {
        module
        for module, tree in _modules(root)
        if any(isinstance(node, ast.Call) and _called_name(node) == name for node in walk_nodes(tree))
    }


def _definers(root: Path, name: str) -> set[str]:
    return {
        module
        for module, tree in _modules(root)
        if any(isinstance(node, ast.FunctionDef) and node.name == name for node in walk_nodes(tree))
    }


def _spelling_the_action(root: Path) -> set[str]:
    return {
        module
        for module, tree in _modules(root)
        if any(
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and node.value.startswith("review_done_reaction")
            for node in walk_nodes(tree)
        )
    }


def _naming(root: Path, constant: str) -> set[str]:
    return {
        module
        for module, tree in _modules(root)
        if any(
            constant in {getattr(node, "id", None), getattr(node, "name", None)}
            for node in walk_nodes(tree)
            if isinstance(node, ast.Name | ast.alias)
        )
    }


def test_only_the_vocabulary_spells_the_action() -> None:
    assert _spelling_the_action(SRC) <= {VOCABULARY}


def test_only_the_home_places_and_takes_back_review_done_reactions() -> None:
    assert _naming(SRC, "REVIEW_DONE_REACTION_PREFIX") == {VOCABULARY, HOME}
    assert _definers(SRC, "retire_stale_review_done_reactions") == {HOME}
    assert _callers(SRC, "retire_stale_review_done_reactions") == {APPROVAL_SYNC}


def test_the_retirement_takes_back_exactly_the_flows_review_reactions_bar_the_check() -> None:
    assert set(REVIEW_DONE_EMOJIS) == {EYES, QUESTION}
