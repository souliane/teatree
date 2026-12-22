"""Citation grounding has one definition of what belongs to a word."""

import ast

from tests.conformance._src_tree import SRC_DIR, parsed_file


def test_citation_word_spans_have_one_owner() -> None:
    definitions = [
        (path.name, node)
        for path in (SRC_DIR / "loops/dream").glob("*.py")
        for node in ast.walk(parsed_file(path))
        if isinstance(node, ast.FunctionDef)
    ]
    owners = [(path, node) for path, node in definitions if node.name == "_word_at"]
    assert [path for path, _ in owners] == ["citation_snap.py"]
    policy = owners[0][1]
    expected = [ast.dump(stmt) for stmt in policy.body]
    assert all([ast.dump(stmt) for stmt in node.body] != expected for _, node in definitions if node is not policy)
