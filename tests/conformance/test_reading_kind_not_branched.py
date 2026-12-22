"""The reading's kind is compared in exactly the two hard-line predicates of the answer contract, nowhere else."""

import ast
from pathlib import Path

from teatree.agents.result_schema_answering import ReadingKind
from tests.conformance._src_tree import python_files

SRC = Path(__file__).resolve().parents[2] / "src" / "teatree"
HOME = "agents/coordinator_answer_contract.py"
HARD_LINES = {"blocks_actions", "standing_rule_line"}
_HARD_LINE_KINDS = {ReadingKind.STANDING_RULE.value, ReadingKind.UNCLEAR.value}
_ALL_KINDS = {kind.value for kind in ReadingKind}


def _enclosing_function(tree: ast.Module, target: ast.AST) -> str:
    owner = ""
    for node in ast.walk(tree):
        is_function = isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
        if is_function and any(child is target for child in ast.walk(node)):
            owner = node.name
    return owner


def _constants(node: ast.Compare) -> set[str]:
    operands = [node.left, *node.comparators]
    return {
        element.value
        for operand in operands
        for element in ast.walk(operand)
        if isinstance(element, ast.Constant) and isinstance(element.value, str)
    }


def kind_comparisons(root: Path) -> set[tuple[str, str]]:
    """Every (file, function) under *root* that names a reading kind in a comparison or by its enum."""
    found: set[tuple[str, str]] = set()
    for path in python_files(root):
        relative = path.relative_to(root).as_posix()
        if relative == "agents/result_schema_answering.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names_the_enum = isinstance(node, ast.Attribute) and ast.unparse(node.value) == "ReadingKind"
            hard_line_literal = isinstance(node, ast.Compare) and bool(_constants(node) & _HARD_LINE_KINDS)
            reads_the_reading = (
                isinstance(node, ast.Compare) and bool(_constants(node) & _ALL_KINDS) and "reading" in ast.unparse(node)
            )
            if names_the_enum or hard_line_literal or reads_the_reading:
                found.add((relative, _enclosing_function(tree, node)))
    return found


def test_the_reading_kind_is_compared_only_by_the_two_hard_line_predicates() -> None:
    assert {site for site in kind_comparisons(SRC) if site[0] != HOME} == set()


def test_the_home_module_does_compare_in_exactly_the_two_hard_lines() -> None:
    assert {function for path, function in kind_comparisons(SRC) if path == HOME} == HARD_LINES


def test_a_comparison_planted_in_another_module_is_found(tmp_path: Path) -> None:
    (tmp_path / "planted.py").write_text(
        'def route(answer):\n    if answer["reading"]["kind"] == "one_off":\n        return 1\n'
        '    return answer["reading"]["kind"] in ("unclear",)\n',
        encoding="utf-8",
    )
    (tmp_path / "by_enum.py").write_text(
        "from x import ReadingKind\n\ndef route(kind):\n    return kind is ReadingKind.QUESTION\n", encoding="utf-8"
    )

    assert kind_comparisons(tmp_path) == {("planted.py", "route"), ("by_enum.py", "route")}
