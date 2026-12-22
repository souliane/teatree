"""A mint a wait or a hold refused has one outcome in started_tickets: ``retry_mints.waits_out``."""

import ast
from pathlib import Path

from tests.conformance._src_tree import SRC_DIR, parsed_file, python_files

STARTED_TICKETS = SRC_DIR / "started_tickets"
ERROR = "TicketWaitingError"
HOME = {("retry_mints.py", "<module>"), ("retry_mints.py", "waits_out")}


def _names_the_error(node: ast.AST) -> bool:
    return (
        (isinstance(node, ast.Name) and node.id == ERROR)
        or (isinstance(node, ast.Attribute) and node.attr == ERROR)
        or (isinstance(node, ast.alias) and node.name == ERROR)
    )


def _readers(root: Path) -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    for path in python_files(root):
        tree = parsed_file(path)
        owner = {
            node: function.name
            for function in ast.walk(tree)
            if isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef)
            for node in ast.walk(function)
        }
        relative = path.relative_to(root).as_posix()
        found |= {(relative, owner.get(node, "<module>")) for node in ast.walk(tree) if _names_the_error(node)}
    return found


def test_only_the_home_reads_a_wait_refusal() -> None:
    assert _readers(STARTED_TICKETS) == HOME


def test_the_scan_sees_a_second_reader(tmp_path: Path) -> None:
    (tmp_path / "second.py").write_text(
        "def by_name(mint):\n"
        "    try:\n"
        "        return mint()\n"
        "    except TicketWaitingError:\n"
        '        return "none"\n'
        "def by_attribute(refused):\n"
        "    return isinstance(refused, errors.TicketWaitingError)\n"
        "def other(mint):\n"
        "    try:\n"
        "        return mint()\n"
        "    except TaskMintRefusedError:\n"
        '        return ""\n',
        encoding="utf-8",
    )
    (tmp_path / "aliased.py").write_text(
        "from teatree.core.models import TicketWaitingError as Waiting\n", encoding="utf-8"
    )
    (tmp_path / "tupled.py").write_text("WAITS = (errors.TicketWaitingError,)\n", encoding="utf-8")

    assert _readers(tmp_path) == {
        ("second.py", "by_name"),
        ("second.py", "by_attribute"),
        ("aliased.py", "<module>"),
        ("tupled.py", "<module>"),
    }
