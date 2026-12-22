"""Whether a review ticket is about our own merge request is answered in one place: ``classed_as_own_request``."""

import ast

from tests.conformance._src_tree import every_src_module

HOME = "teatree/core/modelkit/review_origin.py"


def _compares_with_own(node: ast.AST) -> bool:
    return isinstance(node, ast.Compare) and any(
        isinstance(part, ast.Name) and part.id == "OWN" for part in (node.left, *node.comparators)
    )


def test_no_place_outside_the_home_compares_a_review_origin_with_own() -> None:
    places = {
        f"{path}:{node.lineno}"
        for path, tree in every_src_module()
        if path != HOME
        for node in ast.walk(tree)
        if _compares_with_own(node)
    }

    assert places == set()
