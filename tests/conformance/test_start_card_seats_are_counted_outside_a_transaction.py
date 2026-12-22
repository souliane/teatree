"""The free start seats are counted before a transaction opens: the count is slow and BEGIN IMMEDIATE holds the lock."""

import ast
from pathlib import Path

from tests.conformance._src_tree import REPO_ROOT, python_files
from tests.conformance.test_start_card_seats_are_read_once import SEAT_READS

SRC_ROOT = REPO_ROOT / "src"
REACHES_THE_SEAT_COUNT = SEAT_READS | {"_ask_or_report", "start_or_ask", "intake_free_seats"}


def _name(node: ast.expr) -> str:
    target = node.func if isinstance(node, ast.Call) else node
    return target.id if isinstance(target, ast.Name) else getattr(target, "attr", "")


def _opens_a_transaction(node: ast.AST) -> bool:
    if isinstance(node, ast.With | ast.AsyncWith):
        return any(_name(item.context_expr) == "atomic" for item in node.items)
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
        return any(_name(decorator) == "atomic" for decorator in node.decorator_list)
    return False


def _atomic_bodies(tree: ast.AST) -> list[ast.AST]:
    return [node for node in ast.walk(tree) if _opens_a_transaction(node)]


def seat_counts_inside_a_transaction(root: Path) -> list[str]:
    return sorted(
        {
            f"{path.relative_to(root)}:{call.lineno}"
            for path in python_files(root)
            for block in _atomic_bodies(ast.parse(path.read_text(encoding="utf-8")))
            for call in ast.walk(block)
            if isinstance(call, ast.Call) and _name(call) in REACHES_THE_SEAT_COUNT
        }
    )


def test_no_seat_count_runs_inside_a_transaction() -> None:
    assert seat_counts_inside_a_transaction(SRC_ROOT) == []


def test_the_scan_sees_a_seat_count_inside_a_transaction(tmp_path: Path) -> None:
    (tmp_path / "planted.py").write_text(
        "from django.db import transaction\n"
        "with transaction.atomic():\n"
        "    ticket_start_approval.start_or_ask(ticket)\n"
        "@transaction.atomic\n"
        "def held():\n"
        "    return free_start_seats()\n",
        encoding="utf-8",
    )

    assert seat_counts_inside_a_transaction(tmp_path) == ["planted.py:3", "planted.py:6"]
