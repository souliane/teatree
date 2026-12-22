"""Pin: "is this emoji already on the message, and by whom" is decided in ONE module.

A function that reads a Slack message's ``reactions`` list AND matches a reaction's
``name`` is an "emoji already on" check. Two copies of that check once counted any
reactor, so a colleague's ``:eyes:`` stopped the factory's own. Every such check now
lives in :mod:`teatree.slack_reactors`; a new one anywhere else fails here.
"""

import ast
from pathlib import Path

_SRC = Path(__file__).resolve().parents[2] / "src" / "teatree"
_HOME = _SRC / "slack_reactors.py"

#: Functions that read reaction names for a different question, with the reason.
_ALLOWED: dict[str, str] = {
    "core/review/review_pause.py::_carries_pause_reaction": "a pause emoji by ANY reactor pauses the review",
    "backends/slack/web_reads.py::read_reactions": "lists every emoji name on a message, no identity question",
    "slack_catchup/dm.py::owner_reactions": "replays the admin's reactions as events during listener catch-up",
}


def _string_constants(node: ast.AST) -> set[str]:
    return {sub.value for sub in ast.walk(node) if isinstance(sub, ast.Constant) and isinstance(sub.value, str)}


def _emoji_presence_checks() -> list[str]:
    found: list[str] = []
    for path in sorted(_SRC.rglob("*.py")):
        if path == _HOME:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if {"reactions", "name"} <= _string_constants(node):
                found.append(f"{path.relative_to(_SRC).as_posix()}::{node.name}")
    return found


def test_no_second_emoji_already_on_check_exists() -> None:
    stray = [check for check in _emoji_presence_checks() if check not in _ALLOWED]

    assert stray == [], f"route these through teatree.slack_reactors.reacted_by: {stray}"


def test_every_allowed_entry_still_exists() -> None:
    assert set(_ALLOWED) <= set(_emoji_presence_checks())
