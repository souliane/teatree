"""The run verifier selects HTTP services once for both the checks and the URLs it records."""

import ast

from tests.conformance._src_tree import SRC_DIR, parsed_file


def test_http_service_exclusions_are_decided_once() -> None:
    command = parsed_file(SRC_DIR / "core/management/commands/run.py")
    selections = [
        {entry.value for entry in node.elts if isinstance(entry, ast.Constant)}
        for node in ast.walk(command)
        if isinstance(node, (ast.List, ast.Set, ast.Tuple))
    ]
    assert sum({"postgres", "redis"} <= names for names in selections) == 1
