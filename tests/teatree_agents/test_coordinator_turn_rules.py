"""The coordinating brief carries the owner's turn rules as model instructions; no code reads their words."""

import ast
import re
from pathlib import Path

import pytest
from django.test import TestCase

from teatree.agents import coordinator_turn_rules
from teatree.agents.coordinator_context import owner_context_lines
from teatree.agents.coordinator_turn_rules import TURN_RULE_LINES
from teatree.core.models import Session, Task, Ticket
from tests.factories import TicketFactory

_RULES: dict[str, tuple[str, ...]] = {
    "contract": (
        "at most 8 short lines and 700 characters",
        "status, what blocks, what you need from the admin",
        "one action taken, with its id, or, when no order covers it, one question asked as a card (`needs_user_input`)",
        "never a question in the text",
        "never a paste, a command to run, or 'say yes and I run it' for a read",
    ),
    "reply": (
        "reply only when you have something useful to add",
        "an answer to what was asked of you",
        "a fact the thread lacks",
        "a correction",
        "a decision that needs the admin",
        "`no_reply`",
        "one-line reason",
    ),
    "style": (
        "terse, concise, impactful",
        "lead with the result",
        "no filler",
        "no restating of the question",
        "no sign-off",
    ),
    "grounding": (
        "a claim about what a tool can read (origin/main, the forge, the control database, your skills)",
        "is read this turn and names the path or the sha",
        "'not checked' only for what no tool of yours can read, and then say why",
        "ticket state is never proof",
    ),
    "reading": (
        "one_off | standing_rule | question | batch | unclear",
        "horizon",
        "why",
        "sure",
        "a plain answer or order is one_off and applied once",
        "are unclear: ask one short question in that thread",
        "re-reads your reading of an earlier message",
        "`overrules: true`",
    ),
    "sequencing": (
        "post one plan",
        "start reads and filing at once",
        "ask before bundling merge requests",
        "before a deploy",
        "before changing the admin's objects (show the diff first)",
        "take a second reading from a sub-agent, then ask",
    ),
    "promises": (
        "every 'I will' carries the id of the row that owns it",
        "open_items",
    ),
}


def _text() -> str:
    return " ".join(" ".join(TURN_RULE_LINES).split())


@pytest.mark.parametrize(("rule", "phrases"), _RULES.items(), ids=list(_RULES))
def test_the_block_carries_each_rule(rule: str, phrases: tuple[str, ...]) -> None:
    missing = [phrase for phrase in phrases if phrase not in _text()]

    assert missing == [], f"the {rule} rule no longer says: {missing}"


def test_each_rule_has_its_own_heading_line() -> None:
    headings = {line.split(":", 1)[0] for line in TURN_RULE_LINES if re.match(r"^[A-Z]+:", line)}

    assert headings == {"ORDERS", "REPLY", "CONTRACT", "STYLE", "GROUNDING", "READING", "SEQUENCING", "PROMISES"}


def test_the_rules_are_instructions_to_the_model_and_no_code_reads_his_words() -> None:
    tree = ast.parse(Path(coordinator_turn_rules.__file__).read_text(encoding="utf-8"))

    assert [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)] == []
    assert [node for node in ast.walk(tree) if isinstance(node, ast.Import | ast.ImportFrom)] == []


class TestTheRulesReachEveryOwnerTurn(TestCase):
    def test_the_owner_context_carries_the_turn_rules(self) -> None:
        ticket = TicketFactory(overlay="t3-teatree", state=Ticket.State.NOT_STARTED)
        task = Task.objects.create(
            ticket=ticket,
            session=Session.objects.create(ticket=ticket, agent_id="coordinating"),
            phase="coordinating",
            status=Task.Status.CLAIMED,
        )

        context = "\n".join(owner_context_lines(task))

        assert "\n".join(TURN_RULE_LINES) in context


_REPO = Path(__file__).resolve().parents[2]
_PERMISSION_ASK = re.compile(
    r"\bwait for (?:his|their|the admin's) (?:yes|answer)\b|\bmay i\b|\bsay yes\b", re.IGNORECASE
)
_ORDER_SURFACES = (
    *sorted((_REPO / "src/teatree/agents").glob("coordinat*.py")),
    _REPO / "src/teatree/agents/claude_coordinator_limits.py",
    _REPO / "src/teatree/agents/colleague_run.py",
    *sorted((_REPO / "skills/coordinating").rglob("*.md")),
)


def test_no_coordinator_surface_asks_permission_for_what_an_admin_ordered() -> None:
    home = Path(coordinator_turn_rules.__file__).resolve()
    asks = [
        f"{path.relative_to(_REPO)}: {match.group(0)!r}"
        for path in _ORDER_SURFACES
        if path.resolve() != home
        for match in _PERMISSION_ASK.finditer(path.read_text(encoding="utf-8"))
    ]

    assert asks == []


def test_the_order_rule_has_one_home_and_reaches_every_admin_turn() -> None:
    holders = [
        path.name
        for path in (_REPO / "src/teatree").rglob("*.py")
        if "orders out yourself" in path.read_text(encoding="utf-8")
        or coordinator_turn_rules.ORDER_IS_THE_APPROVAL[:60] in path.read_text(encoding="utf-8")
    ]

    assert holders == ["coordinator_turn_rules.py"]
    assert coordinator_turn_rules.ORDER_IS_THE_APPROVAL in _text()


def test_the_coordinating_skill_quotes_the_order_rule() -> None:
    skill = " ".join((_REPO / "skills/coordinating/SKILL.md").read_text(encoding="utf-8").split())

    assert coordinator_turn_rules.ORDER_IS_THE_APPROVAL.casefold() in skill.casefold()
