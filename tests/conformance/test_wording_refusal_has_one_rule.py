"""A wording refusal is recognised by ``is_comment_check_refusal`` only, and its prefix is never copied by hand."""

import ast
from pathlib import Path

from teatree.core.modelkit.task_failure_taxonomy import COMMENT_CHECK_PREFIX
from tests.conformance._src_tree import parsed_file, python_files

SRC = Path(__file__).resolve().parents[2] / "src"
HOME = "teatree/core/modelkit/task_failure_taxonomy.py"
PREFIX_NAME = "COMMENT_CHECK_PREFIX"
_MEMBERSHIP = (ast.In, ast.NotIn)
_AFFIX_TESTS = frozenset({"startswith", "endswith", "find", "index", "count"})


def _names_the_prefix(node: ast.AST) -> bool:
    return (isinstance(node, ast.Name) and node.id == PREFIX_NAME) or (
        isinstance(node, ast.Attribute) and node.attr == PREFIX_NAME
    )


def _recognises_a_wording_refusal(node: ast.AST) -> bool:
    if isinstance(node, ast.Compare):
        return any(isinstance(op, _MEMBERSHIP) for op in node.ops) and _names_the_prefix(node.left)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in _AFFIX_TESTS:
        return any(_names_the_prefix(part) for argument in node.args for part in ast.walk(argument))
    return False


def _copies_the_prefix(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, str) and COMMENT_CHECK_PREFIX.strip() in node.value


def _second_rules(root: Path) -> list[str]:
    found = []
    for path in python_files(root):
        relative = path.relative_to(root).as_posix()
        if relative == HOME:
            continue
        lines = {
            node.lineno
            for node in ast.walk(parsed_file(path))
            if _recognises_a_wording_refusal(node) or _copies_the_prefix(node)
        }
        found += [f"{relative}:{line}" for line in sorted(lines)]
    return found


def test_no_module_but_the_home_recognises_a_wording_refusal_or_spells_its_prefix() -> None:
    assert _second_rules(SRC) == []


def test_the_scan_sees_a_second_recogniser_and_a_copied_prefix(tmp_path: Path) -> None:
    (tmp_path / "second.py").write_text(
        'refused = COMMENT_CHECK_PREFIX in str(last.get("note", ""))\n'
        "refused = error.startswith(taxonomy.COMMENT_CHECK_PREFIX)\n"
        'message = f"comment check — {refusal}; revise the NIT"\n'
        "kept = COMMENT_CHECK_PREFIX not in note\n"
        'message = f"{COMMENT_CHECK_PREFIX}{refusal}"\n'
        "refused = is_comment_check_refusal(note)\n",
        encoding="utf-8",
    )

    assert _second_rules(tmp_path) == ["second.py:1", "second.py:2", "second.py:3", "second.py:4"]
