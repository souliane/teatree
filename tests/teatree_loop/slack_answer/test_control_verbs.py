"""Only an unambiguous whole-message verb controls a live task, and every verb reads the message without its address."""

import ast
from pathlib import Path

import pytest

from teatree.loop.slack_answer import control_verbs
from teatree.loop.slack_answer.control_verbs import control_verb, is_stop

MENTION = "<@UTESTBOT01>"


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("pause", "pause"),
        ("Resume it, please!", "resume"),
        ("pause task #12.", "pause"),
        ("#12 pause", "pause"),
        ("#12 resume", "resume"),
        ("pause the migration until I review", None),
        ("please pause", None),
        ("pause #12 #13", None),
        ("resume because tests passed", None),
        (f"{MENTION} pause", "pause"),
        (f"{MENTION}, resume task #12.", "resume"),
        (f"{MENTION} please pause", None),
    ],
)
def test_only_a_bare_pause_or_resume_is_a_control_verb(message: str, expected: str | None) -> None:
    assert control_verb(message) == expected


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("stop", True),
        (f"{MENTION} stop", True),
        (f"{MENTION}   /Stop.", True),
        (f"{MENTION}, stop!", True),
        ("<@UTESTBOT01|the-bot> stop", True),
        (f"{MENTION} stop the deploy", False),
        (f"stop {MENTION}", False),
        (f"tell {MENTION} to stop", False),
        (MENTION, False),
    ],
)
def test_a_stop_is_the_whole_message_after_a_leading_mention_of_the_bot(message: str, *, expected: bool) -> None:
    assert is_stop(message) is expected


def test_every_control_verb_reads_the_message_through_the_one_mention_strip() -> None:
    tree = ast.parse(Path(control_verbs.__file__).read_text(encoding="utf-8"))
    verbs = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name != "without_bot_mention"
        and not node.name.startswith("_")
        and [arg.arg for arg in node.args.args][:1] == ["message"]
    ]
    assert {verb.name for verb in verbs} >= {"is_stop", "control_verb"}
    for verb in verbs:
        called = {
            call.func.id for call in ast.walk(verb) if isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
        }
        assert "without_bot_mention" in called, f"{verb.name} reads the raw message"
