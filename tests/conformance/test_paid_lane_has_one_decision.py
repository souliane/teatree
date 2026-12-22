"""Whether a run may be paid for, and where it then goes, is decided in one function."""

import ast
from collections.abc import Iterator

from tests.conformance._src_tree import SRC_DIR, src_modules

_HOME = "agents/credential_policy.py"


def _nodes() -> Iterator[tuple[str, str, ast.AST]]:
    """Every node of the source tree as ``(module, enclosing top-level definition, node)``."""
    for path, tree in src_modules():
        module = path.relative_to(SRC_DIR).as_posix()
        for top in tree.body:
            yield from ((module, getattr(top, "name", ""), node) for node in ast.walk(top))


def test_only_the_paid_lane_decision_reads_the_route_order() -> None:
    readers = {
        (module, owner)
        for module, owner, node in _nodes()
        if isinstance(node, ast.Attribute) and node.attr == "agent_route_order"
    }
    assert readers == {(_HOME, "paid_lanes")}


def test_no_module_of_core_names_the_vertex_lane() -> None:
    named = {module for module, _, node in _nodes() if isinstance(node, ast.Constant) and node.value == "claude_vertex"}
    assert named == set()
