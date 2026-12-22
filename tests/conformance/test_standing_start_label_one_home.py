"""The standing start settings: one reader each, no shipped label; and no module writes a ticket priority mark."""

import ast
from pathlib import Path

from teatree.config.settings import UserSettings
from tests.conformance._src_tree import iter_all_parsed_modules

SRC = Path(__file__).resolve().parents[2] / "src" / "teatree"
SETTING = "standing_start_label"
ASSIGNED_SETTING = "standing_start_assigned"
READER = SRC / "core" / "intake" / "standing_start.py"


def _attribute_reads(tree: ast.Module, setting: str = SETTING) -> list[int]:
    return [node.lineno for node in ast.walk(tree) if isinstance(node, ast.Attribute) and node.attr == setting]


def test_only_the_standing_start_module_reads_the_setting_and_no_label_ships_by_default() -> None:
    reads = [
        f"{path.relative_to(SRC)}:{line}"
        for path, tree in iter_all_parsed_modules(SRC)
        if path != READER
        for line in _attribute_reads(tree)
    ]

    assert reads == []


def test_teatree_ships_no_standing_start_label_so_every_start_asks_until_an_instance_names_one() -> None:
    assert UserSettings().standing_start_label == ""


def test_only_the_standing_start_module_reads_the_assignment_setting() -> None:
    reads = [
        f"{path.relative_to(SRC)}:{line}"
        for path, tree in iter_all_parsed_modules(SRC)
        if path != READER
        for line in _attribute_reads(tree, ASSIGNED_SETTING)
    ]

    assert _attribute_reads(ast.parse(READER.read_text(encoding="utf-8")), ASSIGNED_SETTING)
    assert reads == []


def _priority_writes(tree: ast.Module) -> list[int]:
    lines = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and getattr(node.func, "attr", "") == "merge_extra"
        and any(
            isinstance(item, ast.Constant) and item.value == "priority"
            for keyword in node.keywords
            for item in ast.walk(keyword.value)
        )
    ]
    lines += [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Subscript)
        and isinstance(node.ctx, ast.Store)
        and isinstance(node.slice, ast.Constant)
        and node.slice.value == "priority"
    ]
    return lines


def test_no_module_writes_a_ticket_priority_mark() -> None:
    found = [
        f"{path.relative_to(SRC)}:{line}"
        for path, tree in iter_all_parsed_modules(SRC)
        for line in _priority_writes(tree)
    ]

    assert found == []


def test_the_scan_sees_a_planted_mark_write() -> None:
    planted = ast.parse('ticket.merge_extra(set_keys={"priority": "urgent"})\nticket.extra["priority"] = "urgent"\n')

    assert _priority_writes(planted) == [1, 2]
