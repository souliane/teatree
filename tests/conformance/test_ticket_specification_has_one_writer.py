"""Specification edits and historical folds share the checked issue-description writer."""

import ast

from tests.conformance._src_tree import REPO_ROOT, calling_sites, defining_sites, parsed_file, spelling_sites, spells

_DATED_HEADING = r"\(\d{4}-\d{2}-\d{2}\)"


def test_the_normative_path_and_the_compare_loop_share_one_writer() -> None:
    composer = ["teatree/core/issue_writes/specification.py"]
    assert defining_sites("rewrite_specification") == composer
    assert spelling_sites("Requirement added") == composer
    assert calling_sites("rewrite_specification") == ["teatree/core/issue_hygiene.py"]
    tree = parsed_file(REPO_ROOT / "src/teatree/core/issue_hygiene.py")
    functions = [node for node in tree.body if isinstance(node, ast.FunctionDef)]
    (writer,) = (node for node in functions if node.name == "append_description_section")
    called = {
        node.func.id for node in ast.walk(writer) if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    assert {"rewrite_specification", "write_issue_description"} <= called


def test_the_dated_heading_of_older_descriptions_is_read_in_one_place() -> None:
    assert spelling_sites(_DATED_HEADING) == ["teatree/core/issue_writes/specification.py"]


def test_a_second_spelling_of_the_dated_heading_is_seen() -> None:
    planted = ast.parse('WRAPPER = r"\\n\\n(?:## Dream gaps folded in \\(\\d{4}-\\d{2}-\\d{2}\\)\\n\\n)?"')

    assert spells(planted, _DATED_HEADING)
