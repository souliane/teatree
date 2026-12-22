"""An overlay's review exclusion is asked in one module, on the one input that module builds from the forge's read."""

import ast
from pathlib import Path

from tests._factory_owned import SRC_ROOT
from tests.conformance._src_tree import iter_all_parsed_modules, walk_nodes

_SEAM = "review_exclusion"
_HOME = SRC_ROOT / "core" / "review" / "review_exclusion.py"
_RULE_MODULE = "teatree.approvals.devops_owned"
_SEAM_FORWARDER = SRC_ROOT / "seam_default" / "review_facet.py"


def _references(tree: ast.AST) -> list[int]:
    """Each line naming the seam as a value: a call, an attribute read, or a string a ``getattr`` resolves."""
    return [
        node.lineno
        for node in walk_nodes(tree)
        if (isinstance(node, ast.Attribute) and node.attr == _SEAM)
        or (isinstance(node, ast.Name) and node.id == _SEAM)
        or (isinstance(node, ast.Constant) and node.value == _SEAM)
    ]


def _imports_the_rule(tree: ast.AST) -> bool:
    return any(
        isinstance(node, ast.ImportFrom)
        and node.module == _RULE_MODULE
        and any(alias.name == _SEAM for alias in node.names)
        for node in walk_nodes(tree)
    )


def _trees() -> dict[Path, ast.AST]:
    return dict(iter_all_parsed_modules(SRC_ROOT))


def test_only_its_home_asks_an_overlay_for_the_review_exclusion() -> None:
    sites = {path: lines for path, tree in _trees().items() if (lines := _references(tree))}

    assert _HOME in sites
    assert {str(path.relative_to(SRC_ROOT)): lines for path, lines in sites.items() if path != _HOME} == {}


def test_only_the_seam_forwards_to_the_devops_rule() -> None:
    assert [path for path, tree in _trees().items() if _imports_the_rule(tree)] == [_SEAM_FORWARDER]
