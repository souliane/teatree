"""One module decides which configured review skill tier a pull request's review loads."""

import ast

from tests.conformance._src_tree import SRC_DIR, parsed_file, python_files


def test_the_per_pr_review_tier_has_one_decision() -> None:
    tier_names = {"ARCHITECTURAL_REVIEW_SKILL", "PER_PR_REVIEW_SKILL"}
    owners = [
        (path.name, node.name)
        for path in python_files(SRC_DIR)
        for node in parsed_file(path).body
        if isinstance(node, ast.FunctionDef)
        and tier_names <= {use.id for use in ast.walk(node) if isinstance(use, ast.Name)}
    ]
    assert owners == [("review_skills.py", "accepted_per_pr_review_skills")]


def test_review_extension_scope_has_one_reader() -> None:
    readers = [
        path.relative_to(SRC_DIR).as_posix()
        for path in python_files(SRC_DIR)
        if '"review-extensions"' in path.read_text(encoding="utf-8")
    ]
    assert readers == ["agents/review_skills.py"]
