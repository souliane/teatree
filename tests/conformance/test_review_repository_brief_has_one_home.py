"""The prompt names the repositories and their required heads in one place."""

import ast

from tests.conformance._src_tree import SRC_DIR, parsed_modules


def test_only_the_repository_brief_instructs_a_reviewer_which_repositories_and_heads_to_return() -> None:
    agents = SRC_DIR / "agents"
    writers = {
        (path.relative_to(agents).as_posix(), function.name)
        for path, tree in parsed_modules(agents)
        for function in ast.walk(tree)
        if isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef)
        for node in ast.walk(function)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and ("integration_review.repos" in node.value or '"reviewed_heads":' in node.value)
    }

    assert writers == {("review_verdict_brief.py", "reviewed_heads_brief_lines")}, writers
