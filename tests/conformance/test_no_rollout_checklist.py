"""A rollout checklist lives outside the repository, so the codebase holds no copy of it.

A click on a checkbox of an old checklist message is dropped by the listener without reaching the card answerer.
"""

import ast
import logging
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from teatree.cli.slack.listen import _answer_click
from teatree.utils.run import run_checked

_REPO = Path(__file__).resolve().parents[2]
_SCANNED = ("src", "tests")
_CHECKLIST_MODEL = "ChecklistTick"


def _tracked() -> list[str]:
    return run_checked(["git", "-C", str(_REPO), "ls-files", "--", *_SCANNED]).stdout.splitlines()


def _checklist_models(relative: str) -> bool:
    path = _REPO / relative
    if "migrations" in Path(relative).parts or not path.is_file():
        return False
    text = path.read_text(encoding="utf-8")
    if _CHECKLIST_MODEL not in text:
        return False
    return any(isinstance(node, ast.ClassDef) and node.name == _CHECKLIST_MODEL for node in ast.walk(ast.parse(text)))


def test_no_tracked_file_carries_a_rollout_checklist() -> None:
    tracked = _tracked()
    assert tracked, "git ls-files listed nothing, so this pin would pass on any tree"

    assert [path for path in tracked if "/rollout_checklist/" in path] == []
    assert [path for path in tracked if Path(path).name == "items.json"] == []
    assert [path for path in tracked if path.endswith(".py") and _checklist_models(path)] == []


def test_a_click_on_an_old_checklist_box_is_dropped(caplog: pytest.LogCaptureFixture) -> None:
    backend = MagicMock()
    payload = {
        "type": "block_actions",
        "user": {"id": "U0SOMEONE"},
        "actions": [{"action_id": "checklist:step-1", "type": "checkboxes", "selected_options": []}],
        "message": {"ts": "1795999999.000001", "thread_ts": "1795999998.000001", "text": "old", "blocks": []},
        "channel": {"id": "C0CHECKLIST"},
    }

    with (
        patch("teatree.cli.slack.listen.messaging_from_overlay", return_value=backend),
        patch("teatree.loop.question_click.answer_from_click") as answerer,
        caplog.at_level(logging.WARNING, logger="teatree.cli.slack.listen"),
    ):
        _answer_click("t3-teatree", payload)

    answerer.assert_not_called()
    assert backend.mock_calls == []
    assert "a checkbox click was dropped" in caplog.text
