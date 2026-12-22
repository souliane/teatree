"""One owner card from the ask to the receipt they read, over a fake Slack: every entry point takes the same road."""

import io
import json
from dataclasses import dataclass, field, replace

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.core.modelkit.question_card import CardOption
from teatree.core.models import DeferredQuestion, PendingChatInjection, Session, Task
from teatree.core.models.acting_admin import acting_admin_for
from teatree.core.models.deferred_question import DeferredQuestionError
from teatree.core.models.task_handoff import ACTING_ADMIN_PREFIX, RESUME_ANSWER_PREFIX
from teatree.core.notify_question_drains import drain_unmirrored_deferred_questions
from teatree.core.owner_dm.question_delivery_hold import delivery_hold
from teatree.core.question_heal import live_owner_questions
from teatree.loop.owner_card_composer import compose_pending
from teatree.types import RawAPIDict
from tests._owner_channel import ADMIN_CHANNEL, OWNER_CARD, OWNER_DECISION, OWNER_SLACK_ID
from tests._thread_card_kit import Backend, Sender, owner_event, run_cycle
from tests.factories import planned_ticket

_CARD = replace(
    OWNER_CARD,
    options=(CardOption("Approve", "I go ahead.", recommended=True), CardOption("Decline", "I leave it.")),
)
_WORDED = "Should I keep trying to open the pull request for your work?"
_WHY = "The branch has not reached the remote and only you can say whether to keep going."
_RECEIPT = "You chose: Approve - I go ahead."


@dataclass
class Slack(Backend):
    """The fake transport: a post gets a timestamp and can be read back as the root of its thread."""

    posts: list[RawAPIDict] = field(default_factory=list)

    def post_message(
        self, *, channel: str, text: str, thread_ts: str = "", blocks: list[RawAPIDict] | None = None
    ) -> RawAPIDict:
        _ = blocks
        ts = f"{1800000000 + len(self.posts)}.000100"
        message: RawAPIDict = {"ts": ts, "user": self.auth_user_id, "channel": channel, "text": text}
        if thread_ts:
            message["thread_ts"] = thread_ts
        self.posts.append(message)
        self.thread_replies.setdefault(thread_ts or ts, []).append(message)
        return {"ok": True, "ts": ts}


def _worded(question: str = _WORDED) -> str:
    return json.dumps({"decide": "ask", "reason": "needs them", "question": question, "why": _WHY})


class _OwnerCardRoad(TestCase):
    def setUp(self) -> None:
        self.slack = Slack(user_id=OWNER_SLACK_ID)

    def _send(self) -> int:
        return drain_unmirrored_deferred_questions(user_id=OWNER_SLACK_ID, backend=self.slack)[0]

    def _owner_replies(self, row: DeferredQuestion, text: str = "approve") -> PendingChatInjection:
        seconds, _, _ = row.slack_ts.partition(".")
        ts = f"{int(seconds) + 60}.000200"
        self.slack.message_meta[ts] = {"ts": ts, "thread_ts": row.slack_ts}
        reply = owner_event(self.slack, ts=ts, root=row.slack_ts, text=text, sender=Sender(channel=ADMIN_CHANNEL))
        assert reply is not None
        return reply

    def _assert_answered_and_closed(self, row: DeferredQuestion, reply: PendingChatInjection) -> None:
        row.refresh_from_db()
        reply.refresh_from_db()
        assert row.answer_text == "Approve"
        assert row.resolved_via == DeferredQuestion.ResolvedVia.SLACK
        assert reply.answer_kind == PendingChatInjection.AnswerKind.QUESTION_REPLY
        receipt = self.slack.updates[-1]
        assert (receipt["channel"], receipt["ts"]) == (ADMIN_CHANNEL, row.slack_ts)
        assert _RECEIPT in str(receipt["text"])
        assert not live_owner_questions()
        assert self._send() == 0
        assert len(self.slack.posts) == 1


class TestACardAnAgentParkedOn(_OwnerCardRoad):
    def test_it_is_worded_sent_answered_in_its_thread_resumes_the_run_and_closes_with_his_choice(self) -> None:
        ticket = planned_ticket()
        parked = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="reviewing")
        row = DeferredQuestion.record("Keep trying?", parked_task=parked, card=_CARD)

        assert self._send() == 0
        assert compose_pending(one_shot=lambda _facts: _worded()).composed == 1
        assert self._send() == 1

        row.refresh_from_db()
        [card] = self.slack.posts
        assert (row.slack_channel, row.slack_ts) == (ADMIN_CHANNEL, card["ts"])
        assert _WORDED in str(card["text"])

        reply = self._owner_replies(row)
        report = run_cycle(self.slack)

        assert report.answered_question == 1
        row.refresh_from_db()
        acting = f"{ACTING_ADMIN_PREFIX}{acting_admin_for(row)}"
        assert [task.execution_reason for task in parked.child_tasks.all()] == [
            f"{RESUME_ANSWER_PREFIX} Approve\n{acting}."
        ]
        [(channel, replied_to, said)] = self.slack.replies
        assert (channel, replied_to) == (ADMIN_CHANNEL, reply.slack_ts)
        assert said == "Your message: the task was asked to resume from this answer."
        self._assert_answered_and_closed(row, reply)


class TestACardAskedFromTheCommandLine(_OwnerCardRoad):
    def test_it_reaches_slack_and_binds_his_reply_the_same_way(self) -> None:
        options = [
            {"label": "Approve", "description": "I go ahead.", "recommended": True},
            {"label": "Decline", "description": "I leave it."},
        ]
        out = io.StringIO()
        call_command(
            "questions",
            "record",
            "Can I delete the old build logs?",
            *("--decision", "irreversible"),
            *("--checked", "No retention rule covers them."),
            *("--why", "They fill the disk and cannot be restored once removed."),
            *("--blocker", "Only the owner can approve deleting them."),
            *("--options", json.dumps(options)),
            *("--subject-title", "The old build logs"),
            stdout=out,
        )
        row = DeferredQuestion.objects.get()
        assert f"recorded #{row.pk}." in out.getvalue()

        assert self._send() == 1
        row.refresh_from_db()
        reply = self._owner_replies(row)
        report = run_cycle(self.slack)

        assert report.answered_question == 1
        self._assert_answered_and_closed(row, reply)


class TestAWordingTheCardCheckRefuses(_OwnerCardRoad):
    def test_the_creator_is_told_which_words_to_change_and_the_reworded_card_goes_out(self) -> None:
        with pytest.raises(DeferredQuestionError) as refused:
            DeferredQuestion.record("Is widget_count ready?", **OWNER_DECISION)

        assert "widget_count" in str(refused.value)
        assert "say it in plain words" in str(refused.value)

        DeferredQuestion.record("Is the widget count ready?", **OWNER_DECISION)

        assert self._send() == 1

    def test_a_card_the_factory_words_itself_is_kept_named_and_sent_once_the_wording_is_plain(self) -> None:
        row = DeferredQuestion.record("Keep trying?", card=_CARD)

        assert compose_pending(one_shot=lambda _facts: _worded("Is widget_count ready?")).failed == 1

        row.refresh_from_db()
        assert row.is_pending
        assert delivery_hold(row) == "wording failed once"
        assert self._send() == 0

        assert compose_pending(one_shot=lambda _facts: _worded()).composed == 1
        assert self._send() == 1
