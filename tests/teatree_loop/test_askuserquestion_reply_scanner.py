"""Match a Slack reply to its live ``DeferredQuestion`` and apply it.

The reply matcher is the second leg of the Slack→Claude bridge: it reads
unconsumed ``PendingChatInjection`` user replies, binds each to the
currently-live ``DeferredQuestion`` for that DM channel, applies the
answer, claims the row's ``loop_replied_at`` (so the reactive answer
cycle does NOT spawn an answerer), and reacts ✅ — verify-by-readback
before stamping, leave the row for retry on a readback failure. A reply
with no live question is left to the ordinary DM path (never forced into
a question result).
"""

import hashlib
import json
from dataclasses import dataclass, field

import pytest

from teatree.agents.session_lineage import resume_session_id
from teatree.core.models import DmContext, IssuedSession, PendingChatInjection, Session, Task, TaskAttempt
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.loop.inbound_reading import read_inbound
from teatree.loop.question_binding import AmbiguousCards, BoundAnswer, bind_reply
from teatree.loop.scanners.askuserquestion_reply import AskUserQuestionReplyScanner
from teatree.types import RawAPIDict
from tests._owner_channel import OWNER_DECISION, OWNER_SLACK_ID
from tests.factories import planned_ticket

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db

_CHANNEL = "D-user"
_OPTIONS = [{"label": "Yes"}, {"label": "No"}]


def _options_hash(options: list[dict]) -> str:
    blob = json.dumps(options, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


@dataclass
class FakeMessaging:
    """Self-DM MessagingBackend: every react/post is ungated (self surface)."""

    permalink: str = "https://slack/permalink"
    react_calls: list[tuple[str, str, str]] = field(default_factory=list)
    updates: list[dict[str, object]] = field(default_factory=list)
    raise_on_react: bool = False
    route_token: str = "self"
    user_id: str = OWNER_SLACK_ID
    thread: list[str] = field(default_factory=list)

    def _is_self_dm(self, channel: str) -> bool:
        _ = channel
        return True

    def react_routed(self, *, channel: str, ts: str, emoji: str, as_bot: bool = False) -> RawAPIDict:
        if self.raise_on_react:
            msg = "react down"
            raise RuntimeError(msg)
        self.react_calls.append((channel, ts, emoji))
        return {"ok": True}

    def post_routed(self, *, channel: str, text: str, thread_ts: str = "", as_bot: bool = False) -> RawAPIDict:
        _ = (channel, text, thread_ts)
        return {"ok": True}

    def update_message(self, *, channel: str, ts: str, text: str, blocks: list[RawAPIDict]) -> RawAPIDict:
        self.updates.append({"channel": channel, "ts": ts, "text": text, "blocks": blocks})
        return {"ok": True}

    def get_permalink(self, *, channel: str, ts: str) -> str:
        _ = (channel, ts)
        return self.permalink

    def fetch_thread_replies(self, *, channel: str, thread_ts: str) -> list[RawAPIDict]:
        _ = (channel, thread_ts)
        return [{"ts": ts} for ts in self.thread]


def _record_question(*, generation: int, slack_ts: str, session_id: str = "s", run_id: str = "r") -> DeferredQuestion:
    return DeferredQuestion.record(
        "Ship it?",
        options_json=json.dumps(_OPTIONS),
        options_hash=_options_hash(_OPTIONS),
        session_id=session_id,
        run_id=run_id,
        generation=generation,
        slack_channel=_CHANNEL,
        slack_ts=slack_ts,
    )


def _record_reply(text: str, *, slack_ts: str) -> PendingChatInjection:
    row = PendingChatInjection.record(
        channel=_CHANNEL, slack_ts=slack_ts, text=text, context=DmContext(user_id=OWNER_SLACK_ID)
    )
    assert row is not None
    return row


def _scan(backend: FakeMessaging) -> None:
    AskUserQuestionReplyScanner(backend=backend, overlay="").scan()


class TestAColleaguesBacklogNeverStarvesTheOwnersReply:
    def test_the_owners_reply_is_applied_behind_more_foreign_rows_than_one_batch(self) -> None:
        question = DeferredQuestion.record(
            "Can I ship the widgets?", slack_channel=_CHANNEL, slack_ts="100.0", **OWNER_DECISION
        )
        for number in range(25):
            PendingChatInjection.record(
                channel=_CHANNEL,
                slack_ts=f"{number + 1}.0",
                text="legacy request",
                context=DmContext(user_id="U_COLLEAGUE"),
            )
        _record_reply("Yes", slack_ts="200.0")

        _scan(FakeMessaging())

        question.refresh_from_db()
        assert question.answer_text == "Yes"
        assert not PendingChatInjection.objects.filter(user_id="U_COLLEAGUE", loop_replied_at__isnull=False).exists()


class TestATypedAnswerClosesTheRootCard:
    def test_a_typed_answer_closes_the_root_card(self) -> None:
        question = DeferredQuestion.record(
            "Can I ship the widgets?", slack_channel=_CHANNEL, slack_ts="100.0", **OWNER_DECISION
        )
        _record_reply("Yes", slack_ts="200.0")
        backend = FakeMessaging()

        _scan(backend)

        question.refresh_from_db()
        assert question.answer_text == "Yes"
        [update] = backend.updates
        assert (update["channel"], update["ts"]) == (_CHANNEL, "100.0")
        assert "You chose: Yes" in str(update["text"])
        assert update["blocks"]

    def test_a_reply_sent_before_the_card_was_posted_edits_nothing(self) -> None:
        DeferredQuestion.record("Can I ship the widgets?", slack_channel=_CHANNEL, slack_ts="200.0", **OWNER_DECISION)
        _record_reply("tomorrow, please", slack_ts="150.0")
        backend = FakeMessaging()

        _scan(backend)

        assert backend.updates == []

    def test_a_reply_that_matches_two_cards_in_its_thread_is_left_unclaimed(self) -> None:
        first = _record_question(generation=1, slack_ts="100.2", session_id="s1")
        second = _record_question(generation=1, slack_ts="100.3", session_id="s2")
        reply = PendingChatInjection.record(
            channel=_CHANNEL, slack_ts="200.0", text="Yes", context=DmContext(user_id=OWNER_SLACK_ID, thread_ts="100.1")
        )
        assert reply is not None
        backend = FakeMessaging(thread=["100.1", "100.2", "100.3"])
        assert bind_reply(reply, reader=read_inbound, backend=backend) == AmbiguousCards((first.pk, second.pk))

        _scan(backend)

        reply.refresh_from_db()
        first.refresh_from_db()
        second.refresh_from_db()
        assert reply.loop_replied_at is None
        assert backend.react_calls == []
        assert first.is_pending
        assert second.is_pending

    def test_a_card_thread_reply_is_left_for_the_answer_cycle(self) -> None:
        card = _record_question(generation=1, slack_ts="100.2")
        reply = PendingChatInjection.record(
            channel=_CHANNEL, slack_ts="200.0", text="Yes", context=DmContext(user_id=OWNER_SLACK_ID, thread_ts="100.1")
        )
        assert reply is not None
        backend = FakeMessaging(thread=["100.1", "100.2"])
        assert isinstance(bind_reply(reply, reader=read_inbound, backend=backend), BoundAnswer)

        _scan(backend)

        reply.refresh_from_db()
        card.refresh_from_db()
        assert reply.loop_replied_at is None
        assert backend.react_calls == []
        assert card.is_pending


class TestDigitReplyResolvesOption:
    def test_digit_one_maps_to_first_label_and_claims_row(self) -> None:
        question = _record_question(generation=1, slack_ts="100.0")
        reply = _record_reply("1", slack_ts="200.0")
        backend = FakeMessaging()

        _scan(backend)

        question.refresh_from_db()
        reply.refresh_from_db()
        assert question.answer_text == "Yes"
        assert question.resolved_via == "slack"
        assert question.is_pending is False
        assert reply.loop_replied_at is not None
        assert reply.answer_kind == PendingChatInjection.AnswerKind.QUESTION_REPLY
        assert backend.react_calls == [(_CHANNEL, "200.0", "white_check_mark")]

    def test_digit_two_maps_to_second_label(self) -> None:
        question = _record_question(generation=1, slack_ts="100.0")
        _record_reply("2", slack_ts="200.0")

        _scan(FakeMessaging())

        question.refresh_from_db()
        assert question.answer_text == "No"


class TestFreeTextReply:
    def test_non_digit_applied_verbatim(self) -> None:
        question = _record_question(generation=1, slack_ts="100.0")
        _record_reply("use the staging cluster", slack_ts="200.0")

        _scan(FakeMessaging())

        question.refresh_from_db()
        assert question.answer_text == "use the staging cluster"


class TestOutOfRangeDigit:
    def test_digit_beyond_options_applied_verbatim(self) -> None:
        question = _record_question(generation=1, slack_ts="100.0")
        _record_reply("9", slack_ts="200.0")

        _scan(FakeMessaging())

        question.refresh_from_db()
        assert question.answer_text == "9"


class TestOptionsHashMismatch:
    def test_digit_with_stale_hash_treated_stale_no_wrong_label(self) -> None:
        question = _record_question(generation=1, slack_ts="100.0")
        question.options_hash = "deadbeef"
        question.save(update_fields=["options_hash"])
        reply = _record_reply("1", slack_ts="200.0")

        _scan(FakeMessaging())

        question.refresh_from_db()
        reply.refresh_from_db()
        assert question.is_pending is True
        assert reply.loop_replied_at is None


class TestStaleCases:
    def test_answered_locally_first_leaves_reply_for_generic_path(self) -> None:
        question = _record_question(generation=1, slack_ts="100.0")
        question.apply_answer("local answer", resolved_via="local")
        reply = _record_reply("1", slack_ts="200.0")

        _scan(FakeMessaging())

        question.refresh_from_db()
        reply.refresh_from_db()
        assert question.answer_text == "local answer"
        assert question.resolved_via == "local"
        assert reply.loop_replied_at is None

    def test_agent_advanced_prior_generation_is_stale(self) -> None:
        old = _record_question(generation=1, slack_ts="100.0")
        old.mark_stale("superseded by newer question")
        reply = _record_reply("1", slack_ts="200.0")

        _scan(FakeMessaging())

        old.refresh_from_db()
        reply.refresh_from_db()
        assert old.resolved_via == "stale"
        assert reply.loop_replied_at is None

    def test_reply_before_mirror_ts_does_not_bind(self) -> None:
        question = _record_question(generation=1, slack_ts="500.0")
        reply = _record_reply("1", slack_ts="400.0")

        _scan(FakeMessaging())

        question.refresh_from_db()
        reply.refresh_from_db()
        assert question.is_pending is True
        assert reply.loop_replied_at is None


class TestDoubleReply:
    def test_second_reply_finds_nothing_live_and_is_left_alone(self) -> None:
        question = _record_question(generation=1, slack_ts="100.0")
        first = _record_reply("1", slack_ts="200.0")
        second = _record_reply("2", slack_ts="201.0")

        _scan(FakeMessaging())

        question.refresh_from_db()
        first.refresh_from_db()
        second.refresh_from_db()
        assert question.answer_text == "Yes"
        assert first.loop_replied_at is not None
        assert second.loop_replied_at is None


_RESUME_UUID = "a1b2c3d4-e5f6-7890-abcd-ef1234567890"


class TestParkedTaskHeadlessResume:
    """A bound reply to a headless-lane owner question re-queues a headless resume.

    The question carries a ``parked_task`` correlation; applying the answer
    re-queues a HEADLESS followup that resumes the captured session (via the
    parent_task chain) and prepends the answer to the work prompt — continue
    from the decision point, not restart from scratch, no human terminal.
    """

    def _parked_task(self) -> Task:
        ticket = planned_ticket()
        session = Session.objects.create(ticket=ticket, agent_id=_RESUME_UUID)
        parked = Task.objects.create(
            ticket=ticket,
            session=session,
            phase="coding",
        )
        IssuedSession.objects.create(session_id=_RESUME_UUID, task=parked)
        TaskAttempt.objects.create(task=parked, agent_session_id=_RESUME_UUID)
        return parked

    def test_reply_queues_headless_resume_with_answer_and_resume_session(self) -> None:
        parked = self._parked_task()
        question = DeferredQuestion.record(
            "Which DB host?",
            task_session=parked.session,
            slack_channel=_CHANNEL,
            slack_ts="100.0",
            parked_task=parked,
            **OWNER_DECISION,
        )
        _record_reply("Yes", slack_ts="200.0")

        _scan(FakeMessaging())

        question.refresh_from_db()
        assert question.answer_text == "Yes"
        resume = parked.child_tasks.get()
        assert resume.parent_task_id == parked.pk
        assert "Yes" in resume.execution_reason
        assert resume_session_id(resume) == _RESUME_UUID

    def test_resume_is_not_double_queued_on_re_scan(self) -> None:
        parked = self._parked_task()
        DeferredQuestion.record(
            "Which DB host?",
            task_session=parked.session,
            slack_channel=_CHANNEL,
            slack_ts="100.0",
            parked_task=parked,
            **OWNER_DECISION,
        )
        _record_reply("Yes", slack_ts="200.0")

        _scan(FakeMessaging())
        _scan(FakeMessaging())

        assert parked.child_tasks.count() == 1

    def test_question_without_parked_task_queues_no_resume(self) -> None:
        question = _record_question(generation=1, slack_ts="100.0")
        _record_reply("1", slack_ts="200.0")

        _scan(FakeMessaging())

        question.refresh_from_db()
        assert question.answer_text == "Yes"
        assert not Task.objects.exists()


class TestReadbackFailureLeavesRow:
    def test_react_failure_leaves_reply_and_question_for_retry(self) -> None:
        question = _record_question(generation=1, slack_ts="100.0")
        reply = _record_reply("1", slack_ts="200.0")
        backend = FakeMessaging(raise_on_react=True)

        _scan(backend)

        question.refresh_from_db()
        reply.refresh_from_db()
        assert question.is_pending is True
        assert reply.loop_replied_at is None

    def test_empty_permalink_leaves_reply_for_retry(self) -> None:
        question = _record_question(generation=1, slack_ts="100.0")
        reply = _record_reply("1", slack_ts="200.0")
        backend = FakeMessaging(permalink="")

        _scan(backend)

        question.refresh_from_db()
        reply.refresh_from_db()
        assert question.is_pending is True
        assert reply.loop_replied_at is None
