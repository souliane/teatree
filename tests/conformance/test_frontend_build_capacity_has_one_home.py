"""One launcher decides which services compete for the frontend build slot."""

import ast

from tests.conformance._src_tree import every_src_module


def test_the_build_variants_are_classified_in_one_home() -> None:
    homes = {
        path
        for path, tree in every_src_module()
        for node in ast.walk(tree)
        if isinstance(node, (ast.Compare, ast.Set, ast.Tuple, ast.List, ast.Dict, ast.MatchOr))
        and {"build-frontend", "build-frontend-prod"}
        <= {term.value for term in ast.walk(node) if isinstance(term, ast.Constant) and isinstance(term.value, str)}
    }
    assert homes == {"teatree/core/runners/service_launch.py"}
