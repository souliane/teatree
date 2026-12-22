"""Preview, apply and inspect use the same project hook inventory."""

import ast

from tests.conformance._src_tree import SRC_DIR, src_modules


def test_only_the_shared_reader_names_the_gitlab_project_hooks_collection() -> None:
    assert [
        (path.relative_to(SRC_DIR).as_posix(), function.name)
        for path, tree in src_modules()
        for function in ast.walk(tree)
        if isinstance(function, ast.FunctionDef)
        for node in ast.walk(function)
        if isinstance(node, ast.JoinedStr)
        and [part.value for part in node.values if isinstance(part, ast.Constant)] == ["projects/", "/hooks"]
    ] == [("backends/gitlab/project_hooks.py", "read_project_hooks")]
