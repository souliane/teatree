"""The characters Slack reads as a link, a mention or a label are written down once, beside the card title rule."""

import ast

from tests.conformance._src_tree import every_src_module

HOME = "teatree/core/modelkit/question_card.py"
#: A shell command parser: its redirection and pipe characters are shell syntax, not Slack markup.
SHELL_PARSER = "teatree/eval/command_window.py"
_LINK_MARKUP = frozenset("<>|")
_ALLOWED = _LINK_MARKUP | {"&"}


def _lists_link_markup(tree: ast.Module) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            characters = set(node.value) - set("[]\\")
            if _LINK_MARKUP <= characters <= _ALLOWED:
                return True
    return False


def test_only_the_card_title_rule_lists_the_slack_link_markup() -> None:
    assert {path for path, tree in every_src_module() if _lists_link_markup(tree)} == {HOME, SHELL_PARSER}
