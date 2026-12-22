"""Rules the owner accepted for promotion stay in the skill file each one was placed in.

A rule that bound only a session the owner attends sits in the interactive skill's one reference; a rule the
factory's own agents follow sits in the factory skill that covers its topic. Each pin names the file and one
phrase of the accepted text, so a later edit that drops a rule fails here instead of passing unnoticed.
"""

import re
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_SKILLS = _ROOT / "skills"
_ATTENDED = _SKILLS / "interactive" / "references" / "attended-session-rules.md"

_PINS: list[tuple[str, str]] = [
    (
        "interactive/references/attended-session-rules.md",
        "Before filing a ticket, and before starting work on one, ask the owner and wait for the answer.",
    ),
    (
        "interactive/references/attended-session-rules.md",
        "Never answer that it is owner-only and never ask for a confirmation of it.",
    ),
    ("interactive/references/attended-session-rules.md", "at most eight short lines"),
    (
        "interactive/references/attended-session-rules.md",
        "A bare link, or the word answer, means investigate and draft.",
    ),
    ("interactive/references/attended-session-rules.md", "never from a fixed count"),
    (
        "interactive/references/attended-session-rules.md",
        "Shortening never removes a question, an open point or a precondition.",
    ),
    ("interactive/references/attended-session-rules.md", "The session writes no new harness memory file."),
    (
        "coordinating/SKILL.md",
        "An admin's order, typed or relayed from Slack, is their approval",
    ),
    ("ticket/SKILL.md", "whether to start the ticket at all is the owner's call when they are in the session"),
    ("rules/references/shell-and-files.md", "The password store is not used"),
    ("rules/references/do-work-now.md", "## Never Shrink the Deliverable"),
    ("rules/references/leak-remediation.md", "## A Ticket Description Is One Current Text"),
    ("rules/references/leak-remediation.md", "## Security Wording Stays Off Every Repository Surface"),
    ("rules/references/on-behalf-posting.md", "## Tone Toward Colleagues and Teams"),
    ("rules/references/verification.md", "## Claims That Leave the Factory"),
    (
        "ship/references/merge-and-history-mechanics.md",
        "it is merged without squash, so that the absorbed MRs close as included",
    ),
    ("ship/references/merge-and-history-mechanics.md", "A release tag is made only after the owner says so."),
    ("workspace/SKILL.md", "A ticket's workspace is made once and reused until its PR merges"),
    ("review/references/nit-lane.md", "A nit never blocks a merge"),
    ("review/references/nit-lane.md", "the author decides what to do with each nit"),
]


@pytest.mark.parametrize(("path", "phrase"), _PINS)
def test_an_accepted_rule_stays_where_it_was_placed(path: str, phrase: str) -> None:
    assert phrase in (_SKILLS / path).read_text(encoding="utf-8")


def test_the_interactive_skill_points_to_the_attended_rules_exactly_once() -> None:
    skill = (_SKILLS / "interactive" / "SKILL.md").read_text(encoding="utf-8")
    assert skill.count("](references/attended-session-rules.md)") == 1
    assert _ATTENDED.is_file()


def test_the_attended_rules_hold_the_accepted_sections_in_order() -> None:
    headings = [
        line.removeprefix("## ")
        for line in _ATTENDED.read_text(encoding="utf-8").splitlines()
        if line.startswith("## ")
    ]
    assert headings == [
        "Tickets",
        "Owner orders",
        "Session contract",
        "Short messages",
        "Texts for the owner",
        "Local agents",
        "Memory and promotion",
    ]


def test_the_attended_rules_fix_no_agent_count() -> None:
    text = _ATTENDED.read_text(encoding="utf-8")
    assert not re.search(r"\b(?:at most|up to) (?:about )?(?:\d+|six|three|four|five|eight) (?:local )?agents\b", text)


@pytest.mark.parametrize("path", ["rules/SKILL.md", "rules/references/shell-and-files.md"])
def test_the_rules_name_no_password_store_read(path: str) -> None:
    text = (_SKILLS / path).read_text(encoding="utf-8")
    assert "pass show" not in text
    assert "password-store" not in text
