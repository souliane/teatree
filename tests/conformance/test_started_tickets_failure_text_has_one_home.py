"""A started-ticket failure reads as one text, and only the window module spells how."""

import ast
from itertools import pairwise
from pathlib import Path

from teatree.core.models import Ticket
from teatree.started_tickets.verdict import Unclassifiable
from teatree.started_tickets.window import error_action, failure_text

_PACKAGE = Path(__file__).resolve().parents[2] / "src" / "teatree" / "started_tickets"
_HOME = _PACKAGE / "window.py"
_PREFIX = "error:"


def _names_the_exception_class(node: ast.expr) -> bool:
    if not (isinstance(node, ast.Attribute) and node.attr == "__name__"):
        return False
    named = node.value
    through_type = isinstance(named, ast.Call) and isinstance(named.func, ast.Name) and named.func.id == "type"
    return through_type or (isinstance(named, ast.Attribute) and named.attr == "__class__")


def _spellings(source: str) -> list[int]:
    """The lines that spell an exception as ``Class: message`` or put the error prefix before one."""
    lines: list[int] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.startswith(_PREFIX):
            lines.append(node.lineno)
        if isinstance(node, ast.JoinedStr):
            lines.extend(
                part.lineno
                for part, after in pairwise(node.values)
                if isinstance(part, ast.FormattedValue)
                and _names_the_exception_class(part.value)
                and isinstance(after, ast.Constant)
                and str(after.value).startswith(":")
            )
    return lines


def test_a_failure_reads_as_its_class_and_message() -> None:
    assert failure_text(RuntimeError("no coordinator")) == "RuntimeError: no coordinator"


def test_an_error_action_is_the_failure_text_after_the_error_prefix() -> None:
    assert error_action(RuntimeError("no coordinator")) == "error: RuntimeError: no coordinator"


def test_an_unclassifiable_ticket_carries_the_failure_text() -> None:
    failure = RuntimeError("boom")

    assert Unclassifiable.of(Ticket(), failure).reason == failure_text(failure)


def test_the_scan_finds_each_way_to_spell_the_failure_text() -> None:
    spelled = [
        'f"{type(exc).__name__}: {exc}"',
        'f"the push raised {exc.__class__.__name__}: {exc}"',
        'f"error: {exc!r}"',
        '"error: none"',
    ]

    assert [_spellings(source) for source in spelled] == [[1], [1], [1], [1]]


def test_the_scan_leaves_a_bare_class_name_alone() -> None:
    assert _spellings('f"the check raised {type(exc).__name__}"') == []


def test_only_the_window_module_spells_the_failure_text() -> None:
    modules = sorted(_PACKAGE.glob("*.py"))
    elsewhere = [
        f"{path.name}:{line}"
        for path in modules
        if path != _HOME
        for line in _spellings(path.read_text(encoding="utf-8"))
    ]

    assert _HOME in modules
    assert _spellings(_HOME.read_text(encoding="utf-8")) != []
    assert elsewhere == []
