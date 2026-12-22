"""The phases that write a checkout are one set in the phase module; every reader imports it."""

import ast

from teatree.core.modelkit.phases import CHECKOUT_PHASES
from tests.conformance._src_tree import SRC_DIR, src_modules

_HOME = "core/modelkit/phases.py"


def _lists_the_checkout_phases(tree: ast.Module) -> bool:
    literals = (node for node in ast.walk(tree) if isinstance(node, ast.Set | ast.Tuple | ast.List))
    return any(
        {item.value for item in found.elts if isinstance(item, ast.Constant)} == set(CHECKOUT_PHASES)
        and len(found.elts) == len(CHECKOUT_PHASES)
        for found in literals
    )


def test_the_set_is_listed_only_in_its_home() -> None:
    sites = sorted(
        path.relative_to(SRC_DIR).as_posix() for path, tree in src_modules() if _lists_the_checkout_phases(tree)
    )

    assert sites == [_HOME]


def test_a_planted_copy_is_seen() -> None:
    assert _lists_the_checkout_phases(ast.parse('X = frozenset({"coding", "testing", "debugging"})'))
    assert not _lists_the_checkout_phases(ast.parse('X = frozenset({"coding", "testing"})'))
