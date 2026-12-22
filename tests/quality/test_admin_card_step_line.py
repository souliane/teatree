# test-path: cross-cutting — a fitness test over the card message, its contract and the Slack egress together.
"""Fitness function: an owner card about a task leaves the one Slack egress naming its step, round, task and reason."""

import ast
from pathlib import Path

from django.test import TestCase

from teatree.backends.slack.bot import SlackBotBackend
from teatree.core.models import DeferredQuestion, RoundMetric, Session, Task, TaskAttempt, Ticket
from teatree.core.owner_question_message import STEP_PREFIX, render_blocks, render_text
from tests._owner_channel import ADMIN_CHANNEL, OWNER_CARD, OWNER_SLACK_ID

_RUN = "https://claude.ai/code/session-1"


class _Wire:
    def __init__(self) -> None:
        self.texts: list[object] = []

    def post(self, method: str, *, token: str, json: dict[str, object], idempotent: bool = True) -> dict[str, object]:
        self.texts.append(json.get("text"))
        return {"ok": True, "ts": "1795000000.000001", "channel": json.get("channel")}

    def get(self, method: str, *, token: str, params: dict[str, str | int]) -> dict[str, object]:
        return {"ok": True, "channel": {"id": params.get("channel"), "is_ext_shared": False}}


def _bot() -> tuple[SlackBotBackend, _Wire]:
    backend = SlackBotBackend(bot_token="xoxb-test")
    wire = _Wire()
    backend._http = wire
    return backend, wire


def _task(*, reason: str = "The review found two failing tests. Fix them first.") -> Task:
    ticket = Ticket.objects.create(overlay="t3-teatree", short_description="Remove the nightly fetch")
    session = Session.objects.create(ticket=ticket, overlay="t3-teatree")
    return Task.objects.create(ticket=ticket, session=session, phase="coding", execution_reason=reason)


def _step(text: str) -> str:
    return next(line for line in text.splitlines() if line.startswith(STEP_PREFIX))


class TestEveryCardNamesItsStep(TestCase):
    def test_a_task_bound_card_names_phase_round_attempt_task_and_why_and_is_posted(self) -> None:
        task = _task()
        RoundMetric.objects.create(kind=RoundMetric.Kind.REVIEW, ticket=task.ticket, subject="abc", round_number=2)
        TaskAttempt.objects.create(task=task)
        TaskAttempt.objects.create(task=task, launch_url=_RUN)
        row = DeferredQuestion.record("May I remove the nightly fetch?", card=OWNER_CARD, step_task=task)
        backend, wire = _bot()

        backend.post_message(
            channel=ADMIN_CHANNEL, text=f"<@{OWNER_SLACK_ID}> {render_text(row)}", blocks=render_blocks(row)
        )

        assert _step(str(wire.texts[0])) == (
            f"Step: coding, round 2 (attempt 2) · Task: <{_RUN}|the coding run> · "
            "Why: The review found two failing tests"
        )

    def test_a_card_that_parks_its_task_names_it_without_a_stamp(self) -> None:
        task = _task(reason="")
        row = DeferredQuestion.record("May I remove the nightly fetch?", card=OWNER_CARD, parked_task=task)

        assert _step(render_text(row)) == ("Step: coding (not started yet) · Task: the coding run · Why: not recorded")

    def test_a_card_with_no_task_carries_no_step_line_and_is_posted(self) -> None:
        row = DeferredQuestion.record("May I remove the nightly fetch?", card=OWNER_CARD)
        backend, wire = _bot()

        backend.post_message(channel=ADMIN_CHANNEL, text=f"<@{OWNER_SLACK_ID}> {render_text(row)}")

        assert not any(line.startswith(STEP_PREFIX) for line in str(wire.texts[0]).splitlines())

    def test_a_card_posted_without_its_step_line_is_still_posted(self) -> None:
        row = DeferredQuestion.record("May I remove the nightly fetch?", card=OWNER_CARD, step_task=_task())
        shown = "\n".join(line for line in render_text(row).splitlines() if not line.startswith(STEP_PREFIX))
        text = f"<@{OWNER_SLACK_ID}> {shown}"
        backend, wire = _bot()

        backend.post_message(channel=ADMIN_CHANNEL, text=text)

        assert wire.texts == [text]


def test_the_step_line_has_one_home() -> None:
    source = Path(__file__).resolve().parents[2] / "src" / "teatree"
    homes = {
        path.relative_to(source).as_posix()
        for path in source.rglob("*.py")
        if any(
            isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.startswith(STEP_PREFIX)
            for node in ast.walk(ast.parse(path.read_text()))
        )
    }

    assert homes == {"core/owner_question_message.py"}
