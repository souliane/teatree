"""One report owns the decision that enough distinct PRs match default-branch failures to alert."""

import ast

from tests.conformance._src_tree import SRC_DIR, parsed_file


def test_the_notifier_does_not_decide_from_a_raw_record_count() -> None:
    surface = parsed_file(SRC_DIR / "loop/red_set_surface.py")
    assert not any(isinstance(node, ast.Name) and node.id == "MIN_SET_SIZE" for node in ast.walk(surface))
    assert not any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "len"
        and any(isinstance(arg, ast.Attribute) and arg.attr == "records" for arg in node.args)
        for condition in ast.walk(surface)
        if isinstance(condition, ast.If)
        for node in ast.walk(condition.test)
    )
