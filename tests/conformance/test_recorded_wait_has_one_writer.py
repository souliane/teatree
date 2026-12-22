"""A ticket's recorded wait has one home: ``TicketStatusModel`` writes and parses the ``recorded_wait`` key."""

import ast
from collections import Counter
from pathlib import Path

from tests.conformance._src_tree import python_files

SRC = Path(__file__).resolve().parents[2] / "src"
HOME = "teatree/core/models/ticket_status.py"
WAIT_COMMAND = "teatree/core/management/commands/ticket.py"
WAIT_MIGRATION = "teatree/core/migrations/0015_ticket_wait_deadline.py"
_KEY = "recorded_wait"
_KEY_CONSTANT = "RECORDED_WAIT_KEY"


def _spellings(root: Path) -> Counter[str]:
    found: Counter[str] = Counter()
    for path in python_files(root):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        found.update(
            str(path.relative_to(root))
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and node.value == _KEY
        )
    return found


def _constant_users(root: Path) -> set[str]:
    return {
        str(path.relative_to(root))
        for path in python_files(root)
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if (isinstance(node, ast.Name) and node.id == _KEY_CONSTANT)
        or (isinstance(node, ast.Attribute) and node.attr == _KEY_CONSTANT)
        or (isinstance(node, ast.alias) and node.name == _KEY_CONSTANT)
    }


def test_only_the_ticket_status_model_spells_the_wait_key_and_the_wait_command_only_reports_it() -> None:
    assert _spellings(SRC) == {HOME: 1, WAIT_COMMAND: 1, WAIT_MIGRATION: 1}


def test_only_the_ticket_status_model_names_the_wait_key_constant() -> None:
    assert _constant_users(SRC) == {HOME}


def test_the_recorded_wait_and_the_sweep_use_one_waiting_verdict_constructor() -> None:
    directory = SRC / "teatree/started_tickets"
    readers = {name: ast.parse((directory / f"{name}.py").read_text()) for name in ("sweep", "verdict")}
    constructors = [
        (name, node)
        for name, tree in readers.items()
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and getattr(node.func, "id", "") == "Verdict"
        and any(isinstance(arg, ast.Attribute) and arg.attr == "reason" for arg in node.args)
    ]
    assert [name for name, _ in constructors] == ["verdict"]
    assert any(
        isinstance(node, ast.Call) and getattr(node.func, "id", "") == "waiting_verdict"
        for node in ast.walk(readers["sweep"])
    )


def test_the_scan_sees_a_second_writer(tmp_path: Path) -> None:
    (tmp_path / "second.py").write_text(
        "ticket.merge_extra(set_keys={'recorded_wait': {'reason': 'x'}})\n", encoding="utf-8"
    )

    assert _spellings(tmp_path) == {"second.py": 1}


def test_the_scan_sees_a_second_writer_through_the_constant(tmp_path: Path) -> None:
    (tmp_path / "second.py").write_text(
        "from teatree.core.models.ticket_status import RECORDED_WAIT_KEY\n"
        "ticket.merge_extra(set_keys={RECORDED_WAIT_KEY: {'reason': 'x'}})\n",
        encoding="utf-8",
    )

    assert _constant_users(tmp_path) == {"second.py"}


def test_every_read_under_the_recovery_lease_spends_the_bounded_retry() -> None:
    tree = ast.parse((SRC / "teatree/started_tickets/dispatch.py").read_text(encoding="utf-8"))
    readers = {
        function.name
        for function in ast.walk(tree)
        if isinstance(function, ast.FunctionDef)
        and any(
            isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "build"
            for node in ast.walk(function)
        )
    }
    assert readers == {"_reclassified"}
