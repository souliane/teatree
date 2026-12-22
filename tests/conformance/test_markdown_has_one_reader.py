"""Markdown is read as tokens in one place, which loads the parser on its first read."""

import ast

from tests.conformance._src_tree import package_modules


def test_only_the_markdown_home_imports_the_parser() -> None:
    importers = {
        path
        for path, tree in package_modules().items()
        for node in ast.walk(tree)
        if (isinstance(node, ast.ImportFrom) and (node.module or "").partition(".")[0] == "markdown_it")
        or (isinstance(node, ast.Import) and any(alias.name.partition(".")[0] == "markdown_it" for alias in node.names))
    }

    assert importers == {"utils/markdown_tokens.py"}
