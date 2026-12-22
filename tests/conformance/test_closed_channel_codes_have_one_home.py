"""A Slack channel the reader is not let into is named by one set, ``backend_protocols.CLOSED_CHANNEL_ERROR_CODES``."""

import ast

from tests.conformance._src_tree import every_src_module

HOME = "teatree/core/backend_protocols.py"
CLOSED = {"channel_not_found", "not_in_channel"}


def _spelled_codes(node: ast.AST) -> set[str]:
    elements = node.elts if isinstance(node, ast.Set | ast.Tuple | ast.List) else []
    return {
        element.value for element in elements if isinstance(element, ast.Constant) and isinstance(element.value, str)
    }


def test_no_module_spells_the_closed_channel_codes_again() -> None:
    copies = sorted(
        (path, node.lineno)
        for path, tree in every_src_module()
        if path != HOME
        for node in ast.walk(tree)
        if _spelled_codes(node) == CLOSED
    )

    assert copies == []


def test_the_home_spells_a_missing_channel_once() -> None:
    tree = dict(every_src_module())[HOME]

    assert sum(isinstance(node, ast.Constant) and node.value == "channel_not_found" for node in ast.walk(tree)) == 1


def test_the_bot_token_fallback_reads_the_home_set() -> None:
    tree = dict(every_src_module())["teatree/backends/slack/web_reads.py"]

    assert any(isinstance(node, ast.Name) and node.id == "CLOSED_CHANNEL_ERROR_CODES" for node in ast.walk(tree))
