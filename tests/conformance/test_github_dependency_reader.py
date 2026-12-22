"""GitHub dependency reads belong to the issue-relations adapter."""

import ast

from tests.conformance._src_tree import SRC_DIR, parsed_file, python_files


def test_github_issue_dependency_paths_have_one_reader() -> None:
    github = SRC_DIR / "backends" / "github"
    homes = [
        path.relative_to(github).as_posix()
        for path in python_files(github)
        for node in ast.walk(parsed_file(path))
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and "/dependencies/" in node.value
    ]
    assert homes == ["issue_relations.py"]
