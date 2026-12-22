"""``docs/gates.md`` lists every registered gate and every refusing hook handler."""

import re

import pytest

from hooks.scripts import hook_router
from teatree.hooks.gate_escape import KNOWN_GATES, PROCESS_GATES
from tests.conformance._src_tree import REPO_ROOT
from tests.conformance.test_gate_registry_walk import _literal_call_names

_PAGE = REPO_ROOT / "docs" / "gates.md"
_COLUMNS = (
    "NAME",
    "WHERE (file:line)",
    "BLOCKS / WHEN",
    "WHY",
    "HOW TO PASS",
    "ESCAPE OR WAIVER",
    "KNOWN FAILURE MODES",
    "TESTS",
)
_ROUTED_EVENTS = {"PreToolUse": 10, "Stop": 10, "SubagentStop": 3, "TaskCreated": 1}
_BACKTICKED = re.compile(r"`([^`\n]+)`")


def _name_cells() -> frozenset[str]:
    rows = (line for line in _PAGE.read_text(encoding="utf-8").splitlines() if line.startswith("|"))
    return frozenset(name for row in rows for name in _BACKTICKED.findall(row.split("|")[1]))


def _row_to_add(name: str) -> str:
    cells = " | ".join(f"<{column.lower()}>" for column in _COLUMNS[1:])
    return f"| `{name}` | {cells} |"


def _assert_documented(names: frozenset[str], *, table: str) -> None:
    missing = sorted(names - _name_cells())
    rows = "\n".join(_row_to_add(name) for name in missing)
    assert not missing, f"docs/gates.md has no row for these; add to the '{table}' table:\n{rows}"


def test_the_page_keeps_the_agreed_columns() -> None:
    assert f"| {' | '.join(_COLUMNS)} |" in _PAGE.read_text(encoding="utf-8")


def test_every_hook_gate_id_has_a_row() -> None:
    _assert_documented(KNOWN_GATES | PROCESS_GATES, table="Harness and hooks")


def test_every_core_registry_gate_has_a_row() -> None:
    registered = _literal_call_names("register_gate")
    assert len(registered) >= 8, sorted(registered)
    _assert_documented(registered, table="the area the gate acts in")


@pytest.mark.parametrize(("event", "fewest"), _ROUTED_EVENTS.items())
def test_every_routed_handler_is_named(event: str, fewest: int) -> None:
    handlers = frozenset(handler.__name__ for handler in hook_router._HANDLERS[event])
    assert len(handlers) >= fewest, sorted(handlers)
    named = frozenset(_BACKTICKED.findall(_PAGE.read_text(encoding="utf-8")))
    missing = sorted(handlers - named)
    lines = "\n".join(f"`{name}`" for name in missing)
    assert not missing, f"docs/gates.md never names these {event} handlers; add each to its gate's NAME cell:\n{lines}"
