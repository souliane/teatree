"""The budget and the tick freshness header publish through one locked merge."""

import ast

from tests.conformance._src_tree import REPO_ROOT, parsed_file


def test_both_writers_use_the_same_tick_metadata_publisher() -> None:
    for module, name in (("admit_budget", "write_admit_budget"), ("tick_freshness", "_write_tick_meta")):
        tree = parsed_file(REPO_ROOT / f"src/teatree/loop/{module}.py")
        writer = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == name)
        calls = [node.func for node in ast.walk(writer) if isinstance(node, ast.Call)]
        assert sum(isinstance(func, ast.Name) and func.id == "update_meta" for func in calls) == 1, name
        assert not any(isinstance(func, ast.Attribute) and func.attr in {"write_text", "write_bytes"} for func in calls)
