"""Both published-note commands send deletion through the same review operation."""

import ast
from pathlib import Path

from tests.conformance._src_tree import python_files

REVIEW = Path(__file__).resolve().parents[2] / "src/teatree/cli/review"


def test_one_published_note_deletion_site() -> None:
    sites = {
        (path.stem, function.name)
        for path in python_files(REVIEW)
        for function in ast.walk(ast.parse(path.read_text()))
        if isinstance(function, ast.FunctionDef)
        for call in ast.walk(function)
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) and call.func.attr == "delete"
    }
    draft_sites = {("service", "delete_draft_note"), ("post_impl", "post_draft_note_impl")}
    assert len(sites - draft_sites) == 1, sorted(sites - draft_sites)
