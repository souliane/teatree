"""Both review recording paths share one file attribution decision."""

import ast

from tests.conformance._src_tree import SRC_DIR, python_files


def test_only_the_diff_scope_module_compares_finding_files_to_the_changed_set() -> None:
    owners = {
        file.relative_to(SRC_DIR).as_posix()
        for directory in ("core", "agents")
        for file in python_files(SRC_DIR / directory)
        if "finding.file" in (source := file.read_text(encoding="utf-8"))
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "covers"
        and any(isinstance(arg, ast.Attribute) and arg.attr == "file" for arg in node.args)
    }
    assert owners == {"core/modelkit/diff_scope.py"}
