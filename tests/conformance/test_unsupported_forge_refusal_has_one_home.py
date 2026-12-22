"""A feature with no arm on a forge refuses in one wording, built by ``utils.forge.unsupported_forge``."""

import ast

from teatree.utils.forge import unsupported_forge
from tests.conformance._src_tree import SRC_DIR, src_modules

_HOME = "utils/forge.py"
_WORDING = "not a supported forge"


def _spells_the_wording(source: str) -> bool:
    """Docstrings may describe the refusal; any other string constant, f-string parts included, may not spell it."""
    tree = ast.parse(source)
    docstrings = {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef)
        and node.body
        and isinstance(node.body[0], ast.Expr)
    }
    return any(
        isinstance(node, ast.Constant) and isinstance(node.value, str) and _WORDING in node.value
        for node in ast.walk(tree)
        if id(node) not in docstrings
    )


def test_only_the_home_spells_the_refusal() -> None:
    found = sorted(
        relative
        for path, _tree in src_modules()
        if (relative := path.relative_to(SRC_DIR).as_posix()) != _HOME
        and _spells_the_wording(path.read_text(encoding="utf-8"))
    )

    assert found == []


def test_a_planted_second_wording_is_seen() -> None:
    assert _spells_the_wording('msg = f"{forge} is not a supported forge here"')


def test_the_refusal_names_the_forge_the_feature_and_the_subject() -> None:
    assert unsupported_forge("github", "the PR sweep", "o/r") == (
        "github is not a supported forge for the PR sweep yet ('o/r')"
    )
    assert unsupported_forge("", "pushes") == "unknown is not a supported forge for pushes yet"
