"""The free start seats are one reading per sweep: no loop over held tickets reads them again."""

import ast
from pathlib import Path

from tests.conformance._src_tree import SRC_DIR, python_files

CARD_HOME = SRC_DIR / "core/intake/ticket_start_approval.py"
SEAT_READS = frozenset({"_free_seats", "_free_seats_reading", "_pass_seats", "free_start_seats"})
CARD_CHECKS = ("_ask", "_ask_or_report")
LOOPS = (ast.For, ast.While, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)


def _name(call: ast.Call) -> str:
    return call.func.id if isinstance(call.func, ast.Name) else getattr(call.func, "attr", "")


def _calls(node: ast.AST) -> list[ast.Call]:
    return [call for call in ast.walk(node) if isinstance(call, ast.Call)]


def _seat_reads(node: ast.AST) -> list[int]:
    return [name.lineno for name in ast.walk(node) if isinstance(name, ast.Name) and name.id in SEAT_READS]


def test_no_loop_reads_the_free_seats_and_every_looped_card_check_is_handed_them() -> None:
    tree = ast.parse(CARD_HOME.read_text(encoding="utf-8"))
    loops = [loop for loop in ast.walk(tree) if isinstance(loop, LOOPS)]
    asks = [call for loop in loops for call in _calls(loop) if _name(call) == "_ask_or_report"]

    assert asks, "the sweep no longer asks per held ticket; this pin watches nothing"
    assert not [line for loop in loops for line in _seat_reads(loop)]
    assert all(any(keyword.arg == "seats" for keyword in call.keywords) for call in asks)


def test_a_card_check_that_is_handed_the_seats_reads_none_itself() -> None:
    tree = ast.parse(CARD_HOME.read_text(encoding="utf-8"))
    checks = [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and node.name in CARD_CHECKS]

    assert len(checks) == len(CARD_CHECKS)
    for check in checks:
        assert "seats" in {argument.arg for argument in check.args.kwonlyargs}
        assert not _seat_reads(check)


def _floored_seat_counts(root: Path) -> list[str]:
    floored = []
    for path in python_files(root):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and _name(node) == "max":
                operands: list[ast.expr] = list(node.args)
            elif isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
                operands = list(node.values)
            else:
                continue
            reads_seats = any(_name(operand) in SEAT_READS for operand in operands if isinstance(operand, ast.Call))
            kept_at_one = any(isinstance(operand, ast.Constant) and operand.value == 1 for operand in operands)
            if reads_seats and kept_at_one:
                floored.append(f"{path.relative_to(root)}:{node.lineno}")
    return floored


def test_no_seat_count_is_floored_at_one_so_no_card_goes_out_while_every_seat_is_taken() -> None:
    assert _floored_seat_counts(SRC_DIR) == []


def test_the_scan_sees_a_floored_seat_count(tmp_path: Path) -> None:
    (tmp_path / "second.py").write_text(
        "seats = max(free_start_seats(), 1)\nmore = free_start_seats() or 1\nfine = max(free_start_seats(), 0)\n",
        encoding="utf-8",
    )

    assert _floored_seat_counts(tmp_path) == ["second.py:1", "second.py:2"]
