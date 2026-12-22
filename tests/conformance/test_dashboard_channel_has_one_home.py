"""One function picks the backend that speaks in the dashboard channel; the answer cycle and the poster call it."""

import ast
from pathlib import Path

from tests.conformance._src_tree import SRC_DIR, python_files

_HOME = Path("teatree/core/owner_dm/dashboard_channel.py")
_SELECTOR = "messaging_for_channel"
_CHANNEL = "DASHBOARD_CHANNEL"
_CALLERS = {
    ("teatree/loop/slack_answer/cycle.py", "run_slack_answer_cycle"),
    ("teatree/agents/owner_answer.py", "post_owner_answer"),
    ("teatree/core/answering/admin_message_start.py", "chat_of"),
}


def _uses(path: str, source: str) -> tuple[set[tuple[str, str]], bool]:
    tree = ast.parse(source)
    callers = {
        (path, function.name)
        for function in ast.walk(tree)
        if isinstance(function, ast.FunctionDef)
        for call in ast.walk(function)
        if isinstance(call, ast.Call) and getattr(call.func, "id", "") == _SELECTOR
    }
    names_the_channel = any(isinstance(node, ast.Name) and node.id == _CHANNEL for node in ast.walk(tree))
    return callers, names_the_channel


def _layout(sources: dict[str, str]) -> tuple[set[tuple[str, str]], set[str]]:
    callers: set[tuple[str, str]] = set()
    naming: set[str] = set()
    for path, source in sources.items():
        found, names_the_channel = _uses(path, source)
        callers |= found
        if names_the_channel:
            naming.add(path)
    return callers, naming


def test_the_cycle_and_the_poster_choose_the_backend_through_the_one_selector() -> None:
    sources = {
        path.relative_to(SRC_DIR.parent).as_posix(): path.read_text(encoding="utf-8")
        for path in python_files(SRC_DIR)
        if path.relative_to(SRC_DIR.parent) != _HOME
    }

    callers, naming = _layout(sources)

    assert callers == _CALLERS
    assert naming == set()


def test_a_second_place_that_picks_the_dashboard_backend_is_seen() -> None:
    planted = "def reply(channel):\n    if channel == DASHBOARD_CHANNEL:\n        return 1\n"

    assert _layout({"teatree/loop/other.py": planted}) == (set(), {"teatree/loop/other.py"})
