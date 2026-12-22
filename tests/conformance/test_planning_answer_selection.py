"""One query selects the planning decisions whose answers are still owed an application."""

import ast

from tests.conformance._src_tree import SRC_DIR, parsed_file, python_files


def _selects_planning_decisions(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    keys = {key.arg for key in node.keywords}
    return {"dedupe_marker__startswith", "evidence__decision__in"} <= keys and any(
        isinstance(name, ast.Name) and name.id == "PLANNING_MARKER" for name in ast.walk(node)
    )


def test_the_planning_answer_selection_has_one_home_and_its_writer_owns_the_lock() -> None:
    home = SRC_DIR / "core/answering/answer_waits.py"
    sites = []
    for path in python_files(SRC_DIR):
        if "evidence__decision__in" not in path.read_text(encoding="utf-8"):
            continue
        sites.extend(path for node in ast.walk(parsed_file(path)) if _selects_planning_decisions(node))
    assert sites == [home]
    assert not any(
        isinstance(node, ast.Attribute) and node.attr == "select_for_update" for node in ast.walk(parsed_file(home))
    )
