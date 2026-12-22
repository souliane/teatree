import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from teatree.agents import one_shot
from teatree.core.admission.measured_admission import Decision
from teatree.core.admission_priority import admission_claim_order
from teatree.core.models import DmContext, PendingChatInjection, Session, Task, Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.loop.inbound_reading import InboundIntent, InboundReading, ReadingSource
from teatree.loop.slack_answer.cycle import SlackAnswerReport, run_slack_answer_cycle
from teatree.loop.slack_answer.foreign_operator import UNKNOWN_ASKER_REFUSAL
from teatree.owner_asks import question_answers
from teatree.types import RawAPIDict
from teatree.utils.url_slug import SYNTHETIC_LOOP_UMBRELLA_URL
from tests._expedite_kit import due_today, use_due_label_forge

_OWNER = "UOWNER"
_STRANGER = "USTRANGER"
_BOT = "UBOT"
_CHANNEL = "D1"
_FORGE = "https://gitlab.com/example-group/tooling"
_ROOT_TS = "100.0"
_REPLY_TS = "200.0"
_CLOSED_CARD_REFUSAL = "reply to a current card"


class SlackDownError(RuntimeError):
    def __init__(self) -> None:
        super().__init__("slack down")


@dataclass
class RecordingBackend:
    """A MessagingBackend that models Slack re-parenting a reply to its thread root."""

    user_id: str = _OWNER
    reactions: list[tuple[str, str, str]] = field(default_factory=list)
    replies: list[tuple[str, str, str]] = field(default_factory=list)
    message_meta: dict[str, RawAPIDict] = field(default_factory=dict)
    thread_replies: dict[str, list[RawAPIDict]] = field(default_factory=dict)
    post_ok: bool = True
    acknowledged: bool = True
    omits_ts: bool = False
    post_raises: bool = False
    fetch_fails_for: set[str] = field(default_factory=set)
    react_fails_for: set[str] = field(default_factory=set)
    fetched: list[str] = field(default_factory=list)
    before_react: Callable[[], object] | None = None

    def fetch_message(self, *, channel: str, ts: str) -> RawAPIDict:
        _ = channel
        self.fetched.append(ts)
        if ts in self.fetch_fails_for:
            raise SlackDownError
        return self.message_meta.get(ts, {})

    def fetch_thread_replies(self, *, channel: str, thread_ts: str) -> list[RawAPIDict]:
        _ = channel
        return list(self.thread_replies.get(thread_ts, []))

    def auth_test(self) -> RawAPIDict:
        return {"ok": True, "user_id": _BOT}

    def post_reply(self, *, channel: str, ts: str, text: str) -> RawAPIDict:
        if self.post_raises:
            raise SlackDownError
        if not self.post_ok:
            return {"ok": False, "error": "ratelimited"}
        self.replies.append((channel, ts, text))
        meta = self.message_meta.get(ts, {})
        root = meta.get("thread_ts") or ts
        posted_ts = str(max(Decimal(ts), *map(Decimal, self.message_meta)) + Decimal("0.000001"))
        self.thread_replies.setdefault(str(root), []).append(
            {"ts": posted_ts, "user": _BOT, "text": text, "thread_ts": root}
        )
        return {"ok": self.acknowledged} if self.omits_ts else {"ok": self.acknowledged, "ts": posted_ts}

    def react(self, *, channel: str, ts: str, emoji: str) -> RawAPIDict:
        if self.before_react is not None:
            self.before_react()
            self.before_react = None
        if emoji in self.react_fails_for:
            raise SlackDownError
        self.reactions.append((channel, ts, emoji))
        return {"ok": True}

    def emojis(self) -> list[str]:
        return [emoji for _, _, emoji in self.reactions]


@dataclass
class CountingReader:
    calls: list[str] = field(default_factory=list)

    def __call__(self, text: str) -> InboundReading:
        self.calls.append(text)
        return InboundReading(
            intent=InboundIntent.INSTRUCTION,
            answerable=False,
            work_summary="do the thing",
            source=ReadingSource.HEURISTIC,
        )


@dataclass
class FailingOnceReader(CountingReader):
    def __call__(self, text: str) -> InboundReading:
        if not self.calls:
            self.calls.append(text)
            msg = "model down"
            raise RuntimeError(msg)
        return super().__call__(text)


def _issue_url(number: int, repo: str = "example-factory") -> str:
    return f"{_FORGE}/{repo}/-/work_items/{number}"


def _slack_link(number: int, title: str = "feat: the thing") -> str:
    return f"<{_issue_url(number)}|#{number} ({title})>"


def _ticket(
    number: int, *, repo: str = "example-factory", expedited: bool = False, overlay: str = "t3-teatree"
) -> Ticket:
    return Ticket.objects.create(
        issue_url=_issue_url(number, repo),
        overlay=overlay,
        extra={"issue_title": "feat: the thing", **due_today(expedited=expedited)},
    )


def _pending_question(
    *,
    channel: str = _CHANNEL,
    labels: tuple[str, ...] = ("Yes", "No"),
    slack_ts: str = "50.0",
    parked_for: Ticket | None = None,
) -> DeferredQuestion:
    options = json.dumps([{"label": label} for label in labels], sort_keys=True)
    return DeferredQuestion.record(
        "Ship it?",
        options_json=options,
        options_hash=hashlib.sha256(options.encode()).hexdigest(),
        session_id="s",
        run_id="r",
        generation=1,
        slack_channel=channel,
        slack_ts=slack_ts,
        parked_task=None if parked_for is None else _task(parked_for),
    )


def _task(ticket: Ticket) -> Task:
    session = Session.objects.create(ticket=ticket, agent_id=f"agent-{ticket.pk}")
    return Task.objects.create(ticket=ticket, session=session, phase="coding")


def _answered_question(*, parked_for: Ticket, channel: str = _CHANNEL, asked_by_session: bool = False) -> None:
    options = json.dumps([{"label": "Yes"}], sort_keys=True)
    question = DeferredQuestion.record(
        "Ship it?",
        options_json=options,
        options_hash=hashlib.sha256(options.encode()).hexdigest(),
        session_id="s",
        run_id="r",
        generation=1,
        slack_channel=channel,
        slack_ts=_ROOT_TS,
        parked_task=None if asked_by_session else _task(parked_for),
        task_session=Session.objects.create(ticket=parked_for, agent_id="asker") if asked_by_session else None,
    )
    assert question.apply_answer("Yes", resolved_via=DeferredQuestion.ResolvedVia.SLACK) is not None


def _owner_message(
    text: str,
    backend: RecordingBackend,
    *,
    slack_ts: str = _REPLY_TS,
    thread_ts: str = "",
    user_id: str = _OWNER,
) -> PendingChatInjection:
    row = PendingChatInjection.record(
        channel=_CHANNEL,
        slack_ts=slack_ts,
        text=text,
        overlay="t3-teatree",
        context=DmContext(user_id=user_id, thread_ts=thread_ts),
    )
    assert row is not None
    backend.message_meta[slack_ts] = {"ts": slack_ts, "thread_ts": thread_ts or slack_ts, "text": text}
    return row


def _ticket_thread(backend: RecordingBackend, root_text: str) -> None:
    backend.message_meta[_ROOT_TS] = {"ts": _ROOT_TS, "thread_ts": _ROOT_TS, "text": root_text}


def _cycle(backend: RecordingBackend, reader: CountingReader | None = None) -> CountingReader:
    counting = reader or CountingReader()
    run_slack_answer_cycle(messaging_resolver=lambda _overlay: backend, reader=counting)
    return counting


def _report(backend: RecordingBackend) -> SlackAnswerReport:
    return run_slack_answer_cycle(messaging_resolver=lambda _overlay: backend, reader=CountingReader())


def _flag(ticket: Ticket) -> bool:
    ticket.refresh_from_db()
    return ticket.due_now


def _slack_lane_tickets() -> int:
    return Ticket.objects.filter(issue_url__contains="#slack=").count()


class TestAnUrgentOwnerMessageInATicketThread(TestCase):
    def setUp(self) -> None:
        self.forge = use_due_label_forge(self)
        # A measured box with room (four seats, nothing held): the ranking, not a one-seat degraded host, decides.
        healthy = Decision(count=4, reason="headroom", bound=12, hold=False, inputs={})
        for target, value in (
            ("teatree.core.agent_admission.read_capacity", healthy),
            ("teatree.core.admission.measured_runtime.capacity_inputs", 12),
            ("teatree.core.admission.measured_runtime.recorded_count", 4),
        ):
            patcher = patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_expedites_the_ticket_ranks_its_work_first_and_confirms_once(self) -> None:
        ticket = _ticket(445)
        older = _task(_ticket(500))
        named = _task(ticket)
        backend = RecordingBackend()
        _ticket_thread(backend, f"Review is ready: {_slack_link(445)}")
        _owner_message("this is urgent", backend, thread_ts=_ROOT_TS)

        reader = _cycle(backend)

        assert _flag(ticket) is True
        claimed = Task.objects.claim_next_pending(claimed_by="t", ordering=admission_claim_order())
        assert claimed is not None
        assert claimed.pk == named.pk
        assert claimed.pk != older.pk
        [(_, _, line)] = backend.replies
        assert "#445" in line
        assert "rank first at admission" in line
        assert "No merge gate is relaxed" in " ".join(line.split())
        assert "push" not in line.lower()
        assert reader.calls == []
        assert _slack_lane_tickets() == 0
        assert "white_check_mark" in backend.emojis()

    def test_a_directive_is_confirmed_once_and_not_read_again(self) -> None:
        ticket = _ticket(445)
        backend = RecordingBackend()
        _owner_message("#445 is urgent", backend)

        first = _cycle(backend)
        second = _cycle(backend)

        assert _flag(ticket) is True
        assert len(backend.replies) == 1
        assert first.calls == second.calls == []

    def test_an_earlier_bot_answer_in_the_thread_is_not_its_confirmation(self) -> None:
        ticket = _ticket(445)
        backend = RecordingBackend()
        _owner_message("#445 is urgent", backend)
        backend.thread_replies["200.0"] = [
            {"ts": "200.5", "user": _BOT, "text": "an earlier answer", "thread_ts": "200.0"}
        ]

        _cycle(backend)

        assert _flag(ticket) is True
        [(_, _, line)] = backend.replies
        assert "expedited" in line

    def test_a_ticket_named_in_the_message_wins_over_the_one_the_thread_is_about(self) -> None:
        thread_ticket = _ticket(445)
        named = _ticket(446)
        backend = RecordingBackend()
        _ticket_thread(backend, f"Review is ready: {_slack_link(445)}")
        _owner_message("#446 is urgent", backend, thread_ts=_ROOT_TS)

        _cycle(backend)

        assert (_flag(thread_ticket), _flag(named)) == (False, True)

    def test_a_slack_link_in_a_top_level_message_names_the_ticket(self) -> None:
        ticket = _ticket(445)
        backend = RecordingBackend()
        _owner_message(f"{_slack_link(445)} is urgent", backend)

        reader = _cycle(backend)

        assert _flag(ticket) is True
        assert len(backend.replies) == 1
        assert reader.calls == []

    def test_a_link_to_a_comment_on_the_ticket_names_the_ticket(self) -> None:
        ticket = _ticket(445)
        backend = RecordingBackend()
        _owner_message(f"{_issue_url(445)}#note_77 is urgent", backend)

        _cycle(backend)

        assert _flag(ticket) is True

    def test_a_repo_qualified_number_picks_its_repo_among_equal_numbers(self) -> None:
        factory, billingapi = _ticket(445), _ticket(445, repo="billingapi")
        backend = RecordingBackend()
        _owner_message("billingapi#445 asap", backend)

        _cycle(backend)

        assert (_flag(factory), _flag(billingapi)) == (False, True)

    def test_a_number_also_used_by_another_overlays_ticket_still_names_this_overlays_one(self) -> None:
        ticket, foreign = _ticket(445), _ticket(445, repo="billingapi", overlay="another-overlay")
        backend = RecordingBackend()
        _owner_message("#445 is urgent", backend)

        _cycle(backend)

        assert (_flag(ticket), _flag(foreign)) == (True, False)

    def test_several_named_tickets_are_all_expedited_and_listed(self) -> None:
        first, second = _ticket(445), _ticket(446)
        backend = RecordingBackend()
        _owner_message("#445 and #446 are urgent", backend)

        _cycle(backend)

        assert (_flag(first), _flag(second)) == (True, True)
        [(_, _, line)] = backend.replies
        assert "#445" in line
        assert "#446" in line

    def test_a_thread_on_a_question_a_session_asked_resolves_that_sessions_ticket(self) -> None:
        ticket = _ticket(445)
        _answered_question(parked_for=ticket, asked_by_session=True)
        backend = RecordingBackend()
        _ticket_thread(backend, "Ship it?")
        _owner_message("urgent", backend, thread_ts=_ROOT_TS)

        _cycle(backend)

        assert _flag(ticket) is True

    def test_a_thread_with_two_questions_resolves_the_ticket_of_the_newest_one(self) -> None:
        older, newer = _ticket(445), _ticket(446)
        _answered_question(parked_for=older)
        _answered_question(parked_for=newer)
        backend = RecordingBackend()
        _ticket_thread(backend, "Ship it?")
        _owner_message("urgent", backend, thread_ts=_ROOT_TS)

        _cycle(backend)

        assert (_flag(older), _flag(newer)) == (False, True)

    def test_a_thread_reply_matching_no_option_of_a_pending_question_expedites_the_ticket_it_waits_on(self) -> None:
        parked_for = _ticket(445)
        question = _pending_question(slack_ts=_ROOT_TS, parked_for=parked_for)
        backend = RecordingBackend()
        _owner_message("urgent", backend, thread_ts=_ROOT_TS)

        with patch.object(one_shot, "run_one_shot_strict", return_value='{"option": 0}'):
            _cycle(backend)

        question.refresh_from_db()
        assert question.is_pending
        assert _flag(parked_for) is True
        assert len(backend.replies) == 1

    def test_a_title_with_slack_control_characters_cannot_break_the_confirmation_link(self) -> None:
        ticket = _ticket(445)
        Ticket.objects.filter(pk=ticket.pk).update(short_description="fix <b>x</b> & a|b", extra={})
        backend = RecordingBackend()
        _owner_message("#445 is urgent", backend)

        _cycle(backend)

        [(_, _, line)] = backend.replies
        assert "#445 fix &lt;b&gt;x&lt;/b&gt; &amp; a❘b>" in line
        assert line.count("|") == 1


class TestTheCycleReportOfAnExpedite(TestCase):
    def setUp(self) -> None:
        self.forge = use_due_label_forge(self)

    def test_a_confirmed_expedite_is_reported_as_one_simple_answer(self) -> None:
        ticket = _ticket(445)
        backend = RecordingBackend()
        _owner_message("#445 is a blocker", backend)

        report = _report(backend)

        assert (report.processed, report.answered_simple, report.errors) == (1, 1, 0)
        assert _flag(ticket) is True

    def test_an_unconfirmed_expedite_is_reported_once_when_a_later_cycle_delivers_it(self) -> None:
        _ticket(445)
        backend = RecordingBackend(post_ok=False)
        _owner_message("#445 is urgent", backend)

        undelivered = _report(backend)
        backend.post_ok = True
        delivered = _report(backend)
        idle = _report(backend)

        assert [r.answered_simple for r in (undelivered, delivered, idle)] == [0, 1, 0]

    def test_a_mixed_message_is_reported_by_the_routing_that_follows_the_expedite(self) -> None:
        _ticket(445)
        backend = RecordingBackend()
        _owner_message("#445 is urgent. please also fix the flaky test", backend)

        report = _report(backend)

        assert (report.answered_simple, report.dispatched) == (0, 1)


class TestAMessageThatExpeditesNothing(TestCase):
    def setUp(self) -> None:
        self.forge = use_due_label_forge(self)

    def test_an_unknown_author_changes_nothing_is_not_read_and_is_refused_once(self) -> None:
        ticket = _ticket(445)
        backend = RecordingBackend()
        _ticket_thread(backend, f"Review is ready: {_slack_link(445)}")
        _owner_message("this is urgent", backend, thread_ts=_ROOT_TS, user_id=_STRANGER)

        reader = _cycle(backend)

        assert _flag(ticket) is False
        assert "zap" not in backend.emojis()
        assert [text for _channel, _ts, text in backend.replies] == [UNKNOWN_ASKER_REFUSAL]
        assert reader.calls == []

    def test_the_id_the_owner_cards_are_delivered_to_is_the_owner_too(self) -> None:
        ticket = _ticket(445)
        backend = RecordingBackend()
        _owner_message("#445 is urgent", backend, user_id="UDELIVERED")

        with patch.object(question_answers, "resolve_user_id", return_value="UDELIVERED"):
            reader = _cycle(backend)

        assert _flag(ticket) is True
        assert len(backend.replies) == 1
        assert reader.calls == []

    def test_an_owner_message_with_no_ticket_context_is_routed_normally(self) -> None:
        ticket = _ticket(445)
        backend = RecordingBackend()
        _owner_message("this is urgent", backend)

        reader = _cycle(backend)

        assert _flag(ticket) is False
        assert backend.replies == []
        assert "" not in backend.fetched
        assert reader.calls == []
        assert Task.objects.filter(phase="coordinating").count() == 1

    def test_a_thread_root_that_cannot_be_read_gives_no_ticket_context_and_routes_normally(self) -> None:
        ticket = _ticket(445)
        backend = RecordingBackend(fetch_fails_for={_ROOT_TS})
        _ticket_thread(backend, f"Review is ready: {_slack_link(445)}")
        _owner_message("this is urgent", backend, thread_ts=_ROOT_TS)

        reader = _cycle(backend)

        assert _flag(ticket) is False
        assert backend.replies == []
        assert reader.calls == []
        assert Task.objects.filter(phase="coordinating").count() == 1

    def test_a_thread_on_a_question_with_no_task_links_and_no_ticket_in_its_root_changes_nothing(self) -> None:
        ticket = _ticket(445)
        options = json.dumps([{"label": "Yes"}], sort_keys=True)
        question = DeferredQuestion.record(
            "Ship it?",
            options_json=options,
            options_hash=hashlib.sha256(options.encode()).hexdigest(),
            session_id="s",
            run_id="r",
            generation=1,
            slack_channel=_CHANNEL,
            slack_ts=_ROOT_TS,
        )
        assert question.apply_answer("Yes", resolved_via=DeferredQuestion.ResolvedVia.SLACK) is not None
        backend = RecordingBackend()
        _ticket_thread(backend, "Ship it?")
        _owner_message("urgent", backend, thread_ts=_ROOT_TS)

        reader = _cycle(backend)

        assert _flag(ticket) is False
        assert not [text for _, _, text in backend.replies if _CLOSED_CARD_REFUSAL in text]
        assert reader.calls == []

    def test_a_thread_whose_root_names_several_tickets_changes_none_of_them(self) -> None:
        first, second = _ticket(445), _ticket(446)
        backend = RecordingBackend()
        _ticket_thread(backend, f"Digest: {_slack_link(445)} and {_slack_link(446)}")
        _owner_message("urgent", backend, thread_ts=_ROOT_TS)

        reader = _cycle(backend)

        assert (_flag(first), _flag(second)) == (False, False)
        assert reader.calls == []
        assert Task.objects.filter(phase="coordinating").count() == 1

    def test_a_mixed_message_naming_several_qualified_tickets_changes_none_of_them(self) -> None:
        first, second = _ticket(445), _ticket(446)
        backend = RecordingBackend()
        _owner_message("example-factory#445 is urgent. what is the status of example-factory#446?", backend)

        reader = _cycle(backend)

        assert (_flag(first), _flag(second)) == (False, False)
        assert "zap" not in backend.emojis()
        assert reader.calls == []
        assert Task.objects.filter(phase="coordinating").count() == 1

    def test_a_thread_on_a_question_parked_for_a_settled_ticket_changes_nothing(self) -> None:
        settled = _ticket(445)
        Ticket.objects.filter(pk=settled.pk).update(state=Ticket.State.MERGED)
        _answered_question(parked_for=settled)
        backend = RecordingBackend()
        _ticket_thread(backend, "Ship it?")
        _owner_message("urgent", backend, thread_ts=_ROOT_TS)

        reader = _cycle(backend)

        assert _flag(settled) is False
        assert not [text for _, _, text in backend.replies if _CLOSED_CARD_REFUSAL in text]
        assert reader.calls == []

    def test_a_thread_never_resolves_a_question_parked_for_another_overlays_ticket(self) -> None:
        foreign = _ticket(445, overlay="another-overlay")
        _answered_question(parked_for=foreign)
        backend = RecordingBackend()
        _ticket_thread(backend, "Ship it?")
        _owner_message("urgent", backend, thread_ts=_ROOT_TS)

        reader = _cycle(backend)

        assert _flag(foreign) is False
        assert not [text for _, _, text in backend.replies if _CLOSED_CARD_REFUSAL in text]
        assert reader.calls == []

    def test_a_thread_never_resolves_a_question_parked_in_another_channel(self) -> None:
        elsewhere = _ticket(445)
        _answered_question(parked_for=elsewhere, channel="D2")
        backend = RecordingBackend()
        _ticket_thread(backend, "Ship it?")
        _owner_message("urgent", backend, thread_ts=_ROOT_TS)

        reader = _cycle(backend)

        assert _flag(elsewhere) is False
        assert reader.calls == []
        assert Task.objects.filter(phase="coordinating").count() == 1

    def test_a_number_matching_two_unsettled_tickets_changes_nothing(self) -> None:
        factory, billingapi = _ticket(445), _ticket(445, repo="billingapi")
        backend = RecordingBackend()
        _owner_message("#445 is urgent", backend)

        reader = _cycle(backend)

        assert (_flag(factory), _flag(billingapi)) == (False, False)
        assert reader.calls == []
        assert Task.objects.filter(phase="coordinating").count() == 1

    def test_a_merge_request_with_the_same_number_is_not_a_ticket_to_expedite(self) -> None:
        review = Ticket.objects.create(issue_url=f"{_FORGE}/example-factory/-/merge_requests/445", overlay="t3-teatree")
        backend = RecordingBackend()
        _owner_message("#445 is urgent", backend)

        reader = _cycle(backend)

        assert _flag(review) is False
        assert reader.calls == []
        assert Task.objects.filter(phase="coordinating").count() == 1

    def test_a_synthetic_loop_ticket_is_not_a_ticket_to_expedite(self) -> None:
        synthetic = Ticket.objects.create(issue_url=f"{SYNTHETIC_LOOP_UMBRELLA_URL}#directive=5", overlay="t3-teatree")
        backend = RecordingBackend()
        _owner_message("#5 is urgent", backend)

        reader = _cycle(backend)

        assert _flag(synthetic) is False
        assert reader.calls == []
        assert Task.objects.filter(phase="coordinating").count() == 1

    def test_a_settled_ticket_is_left_alone(self) -> None:
        ticket = _ticket(445)
        Ticket.objects.filter(pk=ticket.pk).update(state=Ticket.State.MERGED)
        backend = RecordingBackend()
        _owner_message("#445 is urgent", backend)

        reader = _cycle(backend)

        assert _flag(ticket) is False
        assert reader.calls == []
        assert Task.objects.filter(phase="coordinating").count() == 1

    def test_a_short_reply_addressed_to_a_pending_question_expedites_no_ticket(self) -> None:
        question = _pending_question()
        sharing_its_number = _ticket(question.pk)
        named = _ticket(445)
        backend = RecordingBackend()
        _owner_message(f"#{question.pk} urgent #445", backend)

        with patch.object(one_shot, "run_one_shot_strict", return_value='{"option": 0}'):
            _cycle(backend)

        question.refresh_from_db()
        assert question.is_pending
        assert (_flag(sharing_its_number), _flag(named)) == (False, False)
        assert backend.replies == []

    def test_an_explicit_urgent_reply_to_a_pending_question_resolves_it_and_expedites_no_ticket(self) -> None:
        question = _pending_question(labels=("Urgent", "Routine"))
        sharing_its_number = _ticket(question.pk)
        backend = RecordingBackend()
        _owner_message(f"#{question.pk} urgent", backend)

        _cycle(backend)

        question.refresh_from_db()
        assert question.answer_text == "Urgent"
        assert not question.is_pending
        assert _flag(sharing_its_number) is False
        assert backend.replies == []

    def test_an_urgent_thread_reply_to_a_pending_question_resolves_it_and_expedites_no_ticket(self) -> None:
        parked_for = _ticket(445)
        question = _pending_question(labels=("Urgent", "Routine"), slack_ts=_ROOT_TS, parked_for=parked_for)
        backend = RecordingBackend()
        _owner_message("urgent", backend, thread_ts=_ROOT_TS)

        _cycle(backend)

        question.refresh_from_db()
        assert question.answer_text == "Urgent"
        assert not question.is_pending
        assert _flag(parked_for) is False
        assert backend.replies == []

    def test_an_id_naming_an_answered_question_still_names_its_ticket(self) -> None:
        question = _pending_question()
        assert question.apply_answer("Yes", resolved_via=DeferredQuestion.ResolvedVia.SLACK) is not None
        ticket = _ticket(question.pk)
        backend = RecordingBackend()
        _owner_message(f"#{question.pk} urgent", backend)

        _cycle(backend)

        assert _flag(ticket) is True

    def test_an_id_naming_a_question_in_another_channel_still_names_its_ticket(self) -> None:
        question = _pending_question(channel="D2")
        ticket = _ticket(question.pk)
        backend = RecordingBackend()
        _owner_message(f"#{question.pk} urgent", backend)

        _cycle(backend)

        assert _flag(ticket) is True


class TestAMixedOwnerMessage(TestCase):
    def setUp(self) -> None:
        self.forge = use_due_label_forge(self)

    def test_expedites_marks_it_with_a_zap_and_still_routes_the_request(self) -> None:
        ticket = _ticket(445)
        backend = RecordingBackend()
        _ticket_thread(backend, f"Review is ready: {_slack_link(445)}")
        _owner_message("this is urgent. please also fix the flaky test", backend, thread_ts=_ROOT_TS)

        reader = _cycle(backend)

        assert _flag(ticket) is True
        assert "zap" in backend.emojis()
        assert "hammer_and_wrench" in backend.emojis()
        assert reader.calls == []
        assert Task.objects.filter(phase="coordinating").count() == 1
        assert Task.objects.filter(phase="coordinating").count() == 1

    def test_a_marker_that_cannot_be_added_still_expedites_and_routes_the_request(self) -> None:
        ticket = _ticket(445)
        backend = RecordingBackend(react_fails_for={"zap"})
        _ticket_thread(backend, f"Review is ready: {_slack_link(445)}")
        _owner_message("this is urgent. please also fix the flaky test", backend, thread_ts=_ROOT_TS)

        reader = _cycle(backend)

        assert _flag(ticket) is True
        assert "zap" not in backend.emojis()
        assert reader.calls == []
        assert Task.objects.filter(phase="coordinating").count() == 1
        assert Task.objects.filter(phase="coordinating").count() == 1


class TestANotUrgentOwnerMessage(TestCase):
    def setUp(self) -> None:
        self.forge = use_due_label_forge(self)

    def test_clears_the_flag_and_says_so_once(self) -> None:
        ticket = _ticket(445, expedited=True)
        backend = RecordingBackend()
        _ticket_thread(backend, f"Review is ready: {_slack_link(445)}")
        _owner_message("not urgent", backend, thread_ts=_ROOT_TS)

        reader = _cycle(backend)

        assert _flag(ticket) is False
        [(_, _, line)] = backend.replies
        assert "expedite cleared" in line
        assert "#445" in line
        assert "rank normally again" in line
        assert reader.calls == []

    def test_a_negator_apart_from_its_cue_leaves_an_expedited_ticket_alone(self) -> None:
        ticket = _ticket(445, expedited=True)
        backend = RecordingBackend()
        _ticket_thread(backend, f"Review is ready: {_slack_link(445)}")
        _owner_message("don't wait on this hotfix", backend, thread_ts=_ROOT_TS)

        reader = _cycle(backend)

        assert _flag(ticket) is True
        assert "zzz" not in backend.emojis()
        assert reader.calls == []
        assert Task.objects.filter(phase="coordinating").count() == 1


class TestAConfirmationThatDoesNotLand(TestCase):
    def setUp(self) -> None:
        self.forge = use_due_label_forge(self)

    def test_a_failed_post_keeps_the_flag_and_the_next_cycle_posts_exactly_one_line(self) -> None:
        ticket = _ticket(445)
        backend = RecordingBackend(post_ok=False)
        _owner_message("#445 is urgent", backend)

        first = _cycle(backend)
        assert _flag(ticket) is True
        assert backend.replies == []
        assert "white_check_mark" not in backend.emojis()

        backend.post_ok = True
        second = _cycle(backend)
        _cycle(backend)

        assert len(backend.replies) == 1
        assert "white_check_mark" in backend.emojis()
        assert first.calls == second.calls == []

    def test_a_reply_the_api_did_not_acknowledge_is_not_confirmed_even_when_it_is_visible(self) -> None:
        ticket = _ticket(445)
        backend = RecordingBackend(acknowledged=False)
        row = _owner_message("#445 is urgent", backend)

        _cycle(backend)

        assert _flag(ticket) is True
        assert len(backend.replies) == 1
        assert PendingChatInjection.objects.get(pk=row.pk).loop_replied_at is None
        assert "white_check_mark" not in backend.emojis()

        backend.acknowledged = True
        _cycle(backend)

        assert len(backend.replies) == 1
        assert PendingChatInjection.objects.get(pk=row.pk).loop_replied_at is not None
        assert "white_check_mark" in backend.emojis()

    def test_a_reply_posted_without_a_returned_timestamp_is_confirmed_only_once_it_is_seen_again(self) -> None:
        ticket = _ticket(445)
        backend = RecordingBackend(omits_ts=True)
        row = _owner_message("#445 is urgent", backend)

        _cycle(backend)

        assert _flag(ticket) is True
        assert PendingChatInjection.objects.get(pk=row.pk).loop_replied_at is None
        assert "white_check_mark" not in backend.emojis()

        _cycle(backend)

        assert len(backend.replies) == 1
        assert PendingChatInjection.objects.get(pk=row.pk).loop_replied_at is not None
        assert "white_check_mark" in backend.emojis()

    def test_a_due_date_the_forge_refuses_to_write_is_never_confirmed(self) -> None:
        ticket = _ticket(445)
        backend = RecordingBackend()
        _owner_message("#445 is urgent", backend)
        self.forge.unavailable.add(ticket.issue_url)

        _cycle(backend)

        assert _flag(ticket) is False
        assert backend.replies == []

    def test_a_post_that_raises_releases_the_claim_and_the_next_cycle_posts_exactly_one_line(self) -> None:
        ticket = _ticket(445)
        backend = RecordingBackend(post_raises=True)
        row = _owner_message("#445 is urgent", backend)

        first = _report(backend)

        assert (first.errors, first.answered_simple) == (1, 0)
        assert "white_check_mark" not in backend.emojis()
        assert _flag(ticket) is True
        assert PendingChatInjection.objects.get(pk=row.pk).loop_replied_at is None

        backend.post_raises = False
        _cycle(backend)

        assert len(backend.replies) == 1
        assert PendingChatInjection.objects.get(pk=row.pk).loop_response_confirmed_at is not None

    def test_a_completion_reaction_that_fails_does_not_post_the_line_again(self) -> None:
        ticket = _ticket(445)
        backend = RecordingBackend(react_fails_for={"white_check_mark"})
        row = _owner_message("#445 is urgent", backend)

        report = run_slack_answer_cycle(messaging_resolver=lambda _overlay: backend, reader=CountingReader())
        _cycle(backend)

        assert report.errors == 0
        assert _flag(ticket) is True
        assert len(backend.replies) == 1
        assert PendingChatInjection.objects.get(pk=row.pk).loop_response_confirmed_at is not None

    def test_a_claim_lost_to_a_concurrent_worker_posts_nothing(self) -> None:
        ticket = _ticket(445)
        backend = RecordingBackend()
        row = _owner_message("#445 is urgent", backend)
        backend.before_react = lambda: PendingChatInjection.objects.get(pk=row.pk).mark_loop_replied(
            PendingChatInjection.AnswerKind.SIMPLE
        )

        _cycle(backend)

        assert _flag(ticket) is False
        assert backend.replies == []
        assert PendingChatInjection.objects.get(pk=row.pk).loop_response_confirmed_at is None

    def test_urgent_on_an_already_expedited_ticket_still_confirms(self) -> None:
        ticket = _ticket(445, expedited=True)
        backend = RecordingBackend()
        _owner_message("#445 is urgent", backend)

        _cycle(backend)

        assert _flag(ticket) is True
        assert len(backend.replies) == 1


class TestARetriedMixedMessage(TestCase):
    def setUp(self) -> None:
        self.forge = use_due_label_forge(self)

    def test_a_later_directive_for_another_ticket_does_not_drop_a_retried_one(self) -> None:
        ticket = _ticket(445)
        other = _ticket(446)
        backend = RecordingBackend()
        first = _owner_message("#445 is urgent. please also fix the flaky test", backend)
        PendingChatInjection.objects.filter(pk=first.pk).update(received_at=timezone.now() - timedelta(minutes=10))
        _owner_message("#446 is urgent", backend, slack_ts="400.0")

        self.forge.unavailable.add(ticket.issue_url)
        _cycle(backend)
        self.forge.unavailable.clear()
        assert (_flag(ticket), _flag(other)) == (False, True)

        _cycle(backend)

        assert _flag(ticket) is True

    def test_a_later_message_that_names_the_ticket_without_a_directive_does_not_drop_a_retried_one(self) -> None:
        ticket = _ticket(445)
        backend = RecordingBackend(post_ok=False)
        first = _owner_message("#445 is urgent", backend)
        _cycle(backend)
        PendingChatInjection.objects.filter(pk=first.pk).update(received_at=timezone.now() - timedelta(minutes=10))
        later = _owner_message("#445 looks fine, thanks", backend, slack_ts="400.0")
        PendingChatInjection.objects.filter(pk=later.pk).update(loop_replied_at=timezone.now())
        backend.post_ok = True

        _cycle(backend)

        assert _flag(ticket) is True
        [(_, _, line)] = backend.replies
        assert "expedited" in line

    def test_a_later_reply_that_answered_a_question_does_not_override_a_retried_directive(self) -> None:
        question = _pending_question()
        ticket = _ticket(question.pk)
        backend = RecordingBackend(post_ok=False)
        _ticket_thread(backend, f"Review is ready: {_slack_link(question.pk)}")
        first = _owner_message("this is urgent", backend, thread_ts=_ROOT_TS)
        _cycle(backend)
        PendingChatInjection.objects.filter(pk=first.pk).update(received_at=timezone.now() - timedelta(minutes=10))
        answer = _owner_message("not urgent", backend, slack_ts="400.0", thread_ts=_ROOT_TS)
        PendingChatInjection.objects.filter(pk=answer.pk).update(
            loop_replied_at=timezone.now(), answer_kind=PendingChatInjection.AnswerKind.QUESTION_REPLY
        )
        backend.post_ok = True

        _cycle(backend)

        assert _flag(ticket) is True
        [(_, _, line)] = backend.replies
        assert "expedited" in line

    def test_a_later_directive_still_waiting_its_turn_does_not_hide_the_earlier_one(self) -> None:
        ticket = _ticket(445)
        backend = RecordingBackend()
        first = _owner_message("#445 is urgent", backend)
        PendingChatInjection.objects.filter(pk=first.pk).update(received_at=timezone.now() - timedelta(minutes=10))
        _owner_message("#445 is not urgent", backend, slack_ts="400.0")

        _cycle(backend)

        assert _flag(ticket) is False
        [(_, _, expedited), (_, _, cleared)] = backend.replies
        assert "expedited" in expedited
        assert "expedite cleared" in cleared

    def test_does_not_override_a_later_owner_clear(self) -> None:
        ticket = _ticket(445)
        backend = RecordingBackend()
        _ticket_thread(backend, f"Review is ready: {_slack_link(445)}")
        stale = _owner_message("this is urgent. please also fix the flaky test", backend, thread_ts=_ROOT_TS)
        PendingChatInjection.objects.filter(pk=stale.pk).update(received_at=timezone.now() - timedelta(minutes=10))
        _owner_message("not urgent", backend, slack_ts="400.0", thread_ts=_ROOT_TS)

        _cycle(backend, FailingOnceReader())
        assert _flag(ticket) is False
        _cycle(backend)

        assert _flag(ticket) is False

    def test_a_later_handled_directive_in_another_channel_does_not_override_a_retried_one(self) -> None:
        ticket = _ticket(445)
        backend = RecordingBackend()
        first = _owner_message("#445 is urgent. please also fix the flaky test", backend)
        PendingChatInjection.objects.filter(pk=first.pk).update(received_at=timezone.now() - timedelta(minutes=10))
        elsewhere = _owner_message("#445 is not urgent", backend, slack_ts="400.0")
        PendingChatInjection.objects.filter(pk=elsewhere.pk).update(channel="D2", loop_replied_at=timezone.now())

        _cycle(backend)

        assert _flag(ticket) is True

    def test_a_later_handled_directive_from_another_user_does_not_override_a_retried_one(self) -> None:
        ticket = _ticket(445)
        backend = RecordingBackend()
        first = _owner_message("#445 is urgent. please also fix the flaky test", backend)
        PendingChatInjection.objects.filter(pk=first.pk).update(received_at=timezone.now() - timedelta(minutes=10))
        stranger = _owner_message("#445 is not urgent", backend, slack_ts="400.0", user_id=_STRANGER)
        PendingChatInjection.objects.filter(pk=stranger.pk).update(loop_replied_at=timezone.now())

        _cycle(backend)

        assert _flag(ticket) is True
