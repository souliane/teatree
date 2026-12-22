"""Integration tests for the reactive Slack-answer cycle.

Real :class:`PendingChatInjection` rows, real classifier, real Task/Ticket
DB writes. Only the Slack network is faked (a recording backend). The
load-bearing assertions:

- :eyes: is reacted **exactly once** per row across cycle re-runs.
- ACK_ONLY posts a reaction, NO thread reply, stamps ``answer_kind=ack``.
- SIMPLE Stage A posts a thread reply with no LLM and stamps ``simple``.
- NEEDS_WORK creates **exactly one** PENDING ``t3:answerer`` Task and
    stamps ``delegated``. NO thread reply: the :eyes: receipt
    is the only acknowledgement on the delegated path.
- A post/readback failure leaves the row unanswered (retry next cycle).
- One bad row never blocks the others.
"""

from dataclasses import dataclass, field, replace
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest

from teatree.core.modelkit.question_card import CardOption
from teatree.core.models import (
    DeferredQuestion,
    DmContext,
    PendingChatInjection,
    PullRequest,
    Session,
    Task,
    ThreadBinding,
    Ticket,
    TicketDmPost,
    TicketDmThread,
)
from teatree.loop.inbound_reading import InboundIntent, InboundReading, ReadingSource
from teatree.loop.slack_answer.cycle import run_slack_answer_cycle
from teatree.types import RawAPIDict
from tests._owner_channel import OWNER_DECISION

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db


_BOT_UID = "UBOT"
_USER_UID = "UUSER"


@dataclass
class RecordingBackend:
    """In-memory MessagingBackend modelling Slack thread re-parenting.

    ``post_reply(ts=<user msg ts>)`` re-parents to the thread ROOT, exactly
    as Slack does: the posted bot reply is appended to ``thread_replies``
    under the user message's thread root, and ``fetch_thread_replies``
    reads from there. ``message_meta`` maps a user-message ts to its
    ``{ts, thread_ts}``, the thread Slack puts the reply in. ``read_after_post`` controls whether
    the just-posted reply is visible on read-back (models a transient
    read failure for the conservative-retry path).
    """

    user_id: str = _USER_UID
    reactions: list[tuple[str, str, str]] = field(default_factory=list)
    replies: list[tuple[str, str, str]] = field(default_factory=list)
    message_meta: dict[str, RawAPIDict] = field(default_factory=dict)
    thread_replies: dict[str, list[RawAPIDict]] = field(default_factory=dict)
    read_after_post: bool = True
    post_reply_raises: bool = False

    def fetch_mentions(self, *, since: str = "") -> list[RawAPIDict]:
        _ = since
        return []

    def fetch_message(self, *, channel: str, ts: str) -> RawAPIDict:
        _ = channel
        return self.message_meta.get(ts, {})

    def fetch_thread_replies(self, *, channel: str, thread_ts: str) -> list[RawAPIDict]:
        _ = channel
        if not self.read_after_post:
            return []
        return list(self.thread_replies.get(thread_ts, []))

    def auth_test(self) -> RawAPIDict:
        return {"ok": True, "user_id": _BOT_UID}

    def post_message(self, *, channel: str, text: str, thread_ts: str = "") -> RawAPIDict:
        _ = (channel, text, thread_ts)
        return {}

    def _root_of(self, ts: str) -> str:
        meta = self.message_meta.get(ts, {})
        thread_ts = meta.get("thread_ts")
        return thread_ts if isinstance(thread_ts, str) and thread_ts else ts

    def post_reply(self, *, channel: str, ts: str, text: str) -> RawAPIDict:
        if self.post_reply_raises:
            msg = "slack 503"
            raise RuntimeError(msg)
        self.replies.append((channel, ts, text))
        root = self._root_of(ts)
        posted_ts = str(Decimal(ts) + Decimal("0.000001"))
        posted = {"ts": posted_ts, "user": _BOT_UID, "text": text, "thread_ts": root}
        self.thread_replies.setdefault(root, []).append(posted)
        return {"ok": True, "ts": posted_ts}

    def open_dm(self, user_id: str) -> str:
        _ = user_id
        return "D1"

    def get_permalink(self, *, channel: str, ts: str) -> str:
        _ = (channel, ts)
        return "https://slack/p1"

    def react(self, *, channel: str, ts: str, emoji: str) -> RawAPIDict:
        self.reactions.append((channel, ts, emoji))
        return {"ok": True}

    def resolve_user_id(self, handle: str) -> str:
        _ = handle
        return ""


class TestTicketThreadStatus:
    @pytest.mark.parametrize("text", ["Can you explain the approach?", "What is the plan?"])
    def test_bound_non_status_question_reaches_live_routing(self, text: str) -> None:
        ticket = Ticket.objects.create(short_description="Explain the work")
        ThreadBinding.bind(ticket=ticket, channel="C1", thread_ts="100.0")
        row = PendingChatInjection.record(
            channel="C1", slack_ts="101.0", text=text, context=DmContext(user_id=_USER_UID, thread_ts="100.0")
        )
        assert row is not None
        backend = RecordingBackend()

        with patch("teatree.loop.slack_answer.cycle._live_receipt", return_value=True) as live_receipt:
            run_slack_answer_cycle(messaging_resolver=_resolver(backend))

        live_receipt.assert_called_once()
        assert backend.replies == []

    def test_bound_status_uses_ticket_rows_without_statusline_or_model(self) -> None:
        ticket = Ticket.objects.create(overlay="", short_description="Fix retry")
        ThreadBinding.bind(ticket=ticket, channel="C1", thread_ts="100.0")
        thread = TicketDmThread.objects.create(ticket=ticket, channel="C1", root_ts="100.0")
        card = replace(OWNER_DECISION["card"], options=())
        question = DeferredQuestion.record("Which action?", card=card, slack_channel="C1", slack_ts="100.5")
        TicketDmPost.objects.create(thread=thread, generation=0, channel="C1", slack_ts="100.5", question=question)
        Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")
        PullRequest.objects.create(
            ticket=ticket, url="https://github.com/example/project/pull/12", repo="example/project", iid="12"
        )
        PullRequest.objects.create(
            ticket=ticket,
            url="https://github.com/example/project/pull/11",
            repo="example/project",
            iid="11",
            state=PullRequest.State.MERGED,
        )
        other = Ticket.objects.create(short_description="Other")
        Task.objects.create(ticket=other, session=Session.objects.create(ticket=other), phase="shipping")
        row = PendingChatInjection.record(
            channel="C1",
            slack_ts="101.0",
            text="what's the status?",
            context=DmContext(user_id=_USER_UID, thread_ts="100.0"),
        )
        assert row is not None
        backend = RecordingBackend()
        backend.message_meta[row.slack_ts] = {"ts": row.slack_ts, "thread_ts": "100.0"}
        reading = InboundReading(
            intent=InboundIntent.QUESTION, answerable=True, work_summary="", source=ReadingSource.HEURISTIC
        )

        with (
            patch(
                "teatree.loop.slack_answer.simple_answer.statusline_for_slack", return_value="global state"
            ) as statusline,
            patch("teatree.loop.slack_answer.simple_answer._run_cheap_turn") as model,
        ):
            report = run_slack_answer_cycle(messaging_resolver=_resolver(backend), reader=lambda _text: reading)

        assert report.answered_simple == 1
        assert f"ticket-{ticket.pk}" in backend.replies[0][2]
        assert ticket.state in backend.replies[0][2]
        assert "coding" in backend.replies[0][2]
        assert "example/project/pull/12" in backend.replies[0][2]
        assert "example/project/pull/11" not in backend.replies[0][2]
        assert "shipping" not in backend.replies[0][2]
        posted_ts = backend.thread_replies["100.0"][0]["ts"]
        assert TicketDmPost.objects.filter(channel="C1", slack_ts=posted_ts).exists()
        assert question.is_pending
        statusline.assert_not_called()
        model.assert_not_called()

    def test_latest_card_answer_with_status_word_binds_before_status_shortcut(self) -> None:
        ticket = Ticket.objects.create(overlay="", short_description="Fix retry")
        ThreadBinding.bind(ticket=ticket, channel="C1", thread_ts="100.0")
        thread = TicketDmThread.objects.create(ticket=ticket, channel="C1", root_ts="100.0")
        card = replace(
            OWNER_DECISION["card"],
            options=(
                CardOption("Status update", "Send the update.", recommended=True),
                CardOption("Wait", "Keep the current state."),
            ),
        )
        question = DeferredQuestion.record("Which action?", card=card, slack_channel="C1", slack_ts="110.0")
        TicketDmPost.objects.create(thread=thread, generation=0, channel="C1", slack_ts="110.0", question=question)
        row = PendingChatInjection.record(
            channel="C1",
            slack_ts="120.0",
            text="Status update",
            context=DmContext(user_id=_USER_UID, thread_ts="100.0"),
        )
        assert row is not None
        backend = RecordingBackend()
        backend.message_meta[row.slack_ts] = {"ts": row.slack_ts, "thread_ts": "100.0"}
        reading = InboundReading(
            intent=InboundIntent.INSTRUCTION, answerable=False, work_summary="", source=ReadingSource.HEURISTIC
        )

        report = run_slack_answer_cycle(messaging_resolver=_resolver(backend), reader=lambda _text: reading)

        question.refresh_from_db()
        assert question.answer_text == "Status update"
        assert report.answered_question == 1
        assert report.answered_simple == 0


class ExactReadBackend(RecordingBackend):
    """Channel history: a single-message read never returns a reply inside a thread."""

    def fetch_message(self, *, channel: str, ts: str) -> RawAPIDict:
        message = super().fetch_message(channel=channel, ts=ts)
        return {} if message.get("thread_ts") not in {None, ts} else message


def _row(text: str, ts: str = "1.0", overlay: str = "", channel: str = "C1") -> PendingChatInjection:
    row = PendingChatInjection.record(
        channel=channel, slack_ts=ts, text=text, overlay=overlay, context=DmContext(user_id=_USER_UID)
    )
    assert row is not None
    return row


def _resolver(backend: RecordingBackend):
    return lambda _overlay: backend


class TestEyesReaction:
    def test_eyes_reacted_exactly_once_across_reruns(self) -> None:
        row = _row("thanks")
        backend = RecordingBackend()

        run_slack_answer_cycle(messaging_resolver=_resolver(backend))
        run_slack_answer_cycle(messaging_resolver=_resolver(backend))

        eyes = [r for r in backend.reactions if r[2] in {"eyes", ":eyes:", "👀"}]
        assert len(eyes) == 1
        row.refresh_from_db()
        assert row.eyes_reacted_at is not None


class TestAckOnly:
    def test_ack_reacts_and_marks_without_thread_reply(self) -> None:
        row = _row("thanks!")
        backend = RecordingBackend()

        report = run_slack_answer_cycle(messaging_resolver=_resolver(backend))

        assert backend.replies == []  # NO thread post for an ack
        row.refresh_from_db()
        assert row.answer_kind == "ack"
        assert row.loop_replied_at is not None
        assert row.loop_response_confirmed_at is None
        assert report.acked == 1


class TestSimple:
    def test_simple_stage_a_posts_reply_no_llm(self) -> None:
        row = _row("what's the status?")
        backend = RecordingBackend()

        with (
            patch(
                "teatree.loop.slack_answer.simple_answer.statusline_for_slack",
                return_value="overlay=acme\nticket=#1\n",
            ),
            patch("teatree.loop.slack_answer.simple_answer._run_cheap_turn") as cheap,
        ):
            report = run_slack_answer_cycle(messaging_resolver=_resolver(backend))

        cheap.assert_not_called()
        assert len(backend.replies) == 1
        channel, ts, text = backend.replies[0]
        assert (channel, ts) == ("C1", "1.0")  # threaded under the user msg
        assert "overlay=acme" in text
        row.refresh_from_db()
        assert row.answer_kind == "simple"
        assert row.loop_response_confirmed_at is not None
        assert report.answered_simple == 1

    def test_an_answer_to_a_reply_in_a_thread_is_read_back_in_that_thread_and_posted_once(self) -> None:
        row = PendingChatInjection.record(
            channel="C1",
            slack_ts="101.0",
            text="what's the status?",
            context=DmContext(user_id=_USER_UID, thread_ts="100.0"),
        )
        assert row is not None
        backend = ExactReadBackend()
        backend.message_meta["101.0"] = {"ts": "101.0", "thread_ts": "100.0"}

        with patch("teatree.loop.slack_answer.simple_answer.statusline_for_slack", return_value="overlay=acme\n"):
            run_slack_answer_cycle(messaging_resolver=_resolver(backend))
            run_slack_answer_cycle(messaging_resolver=_resolver(backend))

        row.refresh_from_db()
        assert len(backend.replies) == 1
        assert row.loop_response_confirmed_at is not None

    def test_simple_not_stamped_when_readback_fails(self) -> None:
        row = _row("what's the status?")
        backend = RecordingBackend(read_after_post=False)

        with patch(
            "teatree.loop.slack_answer.simple_answer.statusline_for_slack",
            return_value="overlay=acme\nticket=#1\n",
        ):
            run_slack_answer_cycle(messaging_resolver=_resolver(backend))

        row.refresh_from_db()
        assert row.loop_replied_at is None  # retry next cycle (fail-safe)
        assert row.loop_response_confirmed_at is None

    def test_simple_not_stamped_when_post_raises(self) -> None:
        row = _row("what's the status?")
        backend = RecordingBackend(post_reply_raises=True)

        with patch(
            "teatree.loop.slack_answer.simple_answer.statusline_for_slack",
            return_value="overlay=acme\nticket=#1\n",
        ):
            run_slack_answer_cycle(messaging_resolver=_resolver(backend))

        row.refresh_from_db()
        assert row.loop_replied_at is None
        assert row.loop_response_confirmed_at is None

    def test_process_crash_after_claim_has_no_delivery_receipt(self) -> None:
        row = _row("what's the status?")
        backend = RecordingBackend()

        with (
            patch("teatree.loop.slack_answer.simple_answer.statusline_for_slack", return_value="overlay=acme\n"),
            patch.object(backend, "post_reply", side_effect=SystemExit("simulated process death")),
            pytest.raises(SystemExit),
        ):
            run_slack_answer_cycle(messaging_resolver=_resolver(backend))

        row.refresh_from_db()
        assert row.loop_replied_at is not None
        assert row.answer_kind == PendingChatInjection.AnswerKind.SIMPLE
        assert row.loop_response_confirmed_at is None


class TestNonRootUserMessageReadBack:
    """Non-root user-message read-back is keyed on the thread ROOT the message was recorded in.

    A user message that is itself a thread reply (non-root ts) must
    verify and dedup against the thread ROOT, not the user-message ts.

    The bot reply re-parents to the root, so a read-back keyed on the
    non-root user-message ts misses it: the verification would wrongly
    stamp the delivered reply as absent (→ unstamped, re-posts next cycle =
    duplicate) and a second cooperating answerer's dedup would see "no
    prior reply" and post a duplicate. Reading back under the recorded root makes both
    reads find the just-posted reply.
    """

    _ROOT = "1780770000.000100"
    _USER_REPLY_TS = "1780772700.000100"

    def _non_root_row(self) -> PendingChatInjection:
        row = PendingChatInjection.record(
            channel="C1",
            slack_ts=self._USER_REPLY_TS,
            text="what's the status?",
            context=DmContext(user_id=_USER_UID, thread_ts=self._ROOT),
        )
        assert row is not None
        return row

    def _non_root_backend(self) -> RecordingBackend:
        return RecordingBackend(
            message_meta={self._USER_REPLY_TS: {"ts": self._USER_REPLY_TS, "thread_ts": self._ROOT, "user": _USER_UID}}
        )

    def test_delivered_reply_under_root_is_verified_and_stamped(self) -> None:
        row = self._non_root_row()
        backend = self._non_root_backend()

        with patch(
            "teatree.loop.slack_answer.simple_answer.statusline_for_slack",
            return_value="overlay=acme\nticket=#1\n",
        ):
            run_slack_answer_cycle(messaging_resolver=_resolver(backend))

        assert len(backend.replies) == 1  # exactly one answer posted
        assert self._ROOT in backend.thread_replies  # re-parented to the root
        row.refresh_from_db()
        assert row.answer_kind == "simple"
        assert row.loop_replied_at is not None  # verification found it under the root

    def test_rerun_does_not_post_a_duplicate_answer_under_root(self) -> None:
        """A second answerer (fresh row, no shared CAS) must dedup on the root.

        Models the cross-agent duplicate: a reply already exists under
        the root; the dedup read keyed on the root finds it and skips the
        post. Keyed on the non-root user-message ts it would see nothing
        and post a duplicate.
        """
        backend = self._non_root_backend()
        backend.thread_replies[self._ROOT] = [
            {"ts": "1780772700.000101", "user": _BOT_UID, "text": "overlay=acme", "thread_ts": self._ROOT}
        ]
        row = self._non_root_row()

        with patch(
            "teatree.loop.slack_answer.simple_answer.statusline_for_slack",
            return_value="overlay=acme\nticket=#1\n",
        ):
            run_slack_answer_cycle(messaging_resolver=_resolver(backend))

        assert backend.replies == []  # dedup short-circuited the post
        row.refresh_from_db()
        assert row.answer_kind == "simple"  # treated as already-answered
        assert row.loop_replied_at is not None

    def test_old_bot_answer_in_thread_does_not_cover_new_owner_question(self) -> None:
        backend = self._non_root_backend()
        backend.thread_replies[self._ROOT] = [
            {"ts": "1780770500.000001", "user": _BOT_UID, "text": "old answer", "thread_ts": self._ROOT}
        ]
        row = self._non_root_row()

        with patch("teatree.loop.slack_answer.simple_answer.statusline_for_slack", return_value="overlay=acme\n"):
            run_slack_answer_cycle(messaging_resolver=_resolver(backend))

        assert len(backend.replies) == 1
        row.refresh_from_db()
        assert row.loop_response_confirmed_at is not None


class TestNeedsWorkDelegation:
    def test_creates_one_pending_answerer_task_and_stamps_delegated(self) -> None:
        row = _row("fix the failing pipeline")
        backend = RecordingBackend()

        report = run_slack_answer_cycle(messaging_resolver=_resolver(backend))

        tasks = Task.objects.filter(phase="answering", status=Task.Status.PENDING)
        assert tasks.count() == 1
        task = tasks.get()
        assert task.ticket.role == Ticket.Role.AUTHOR
        assert "1.0" in task.execution_reason
        # NO thread reply on the delegated path. The :eyes: react
        # fired earlier in the cycle is the only acknowledgement.
        assert backend.replies == []
        row.refresh_from_db()
        assert row.answer_kind == "delegated"
        assert report.dispatched == 1

    def test_rerun_does_not_create_a_second_task(self) -> None:
        _row("investigate the flaky test")
        backend = RecordingBackend()

        run_slack_answer_cycle(messaging_resolver=_resolver(backend))
        run_slack_answer_cycle(messaging_resolver=_resolver(backend))

        assert Task.objects.filter(phase="answering").count() == 1


class TestLinkOnlyDmDoesNotMisfireStatusline:
    """A link-only inbound DM must NOT get the default statusline reply.

    An X.com status link contains the substring "status", which used to
    mis-classify the DM as a SIMPLE status request, so the cycle posted
    the statusline content threaded under the unrelated link DM. A bare
    URL has no status intent → delegate, never a threaded statusline.
    """

    def test_x_link_only_dm_posts_no_statusline_and_no_threaded_reply(self) -> None:
        row = _row("https://x.com/user/status/1780726000000100")
        backend = RecordingBackend()

        with patch(
            "teatree.loop.slack_answer.simple_answer.statusline_for_slack",
            return_value="self-improve 10m · tick 11m\nstarted · coded · tested\n",
        ):
            report = run_slack_answer_cycle(messaging_resolver=_resolver(backend))

        assert backend.replies == []  # no statusline dump, no threaded reply
        row.refresh_from_db()
        assert row.answer_kind != "simple"
        assert report.answered_simple == 0
        tasks = Task.objects.filter(phase="answering", status=Task.Status.PENDING)
        assert tasks.count() == 1  # left for the real handler (delegated)


class TestRowIsolation:
    def test_one_bad_row_does_not_block_others(self, monkeypatch: pytest.MonkeyPatch) -> None:
        bad = _row("thanks", ts="1.0", channel="C1")
        good = _row("ok", ts="2.0", channel="C2")
        PendingChatInjection.objects.filter(pk=good.pk).update(received_at=bad.received_at + timedelta(minutes=2))
        backend = RecordingBackend()

        # Make the first row's react raise, the rest must still process.
        original_react = backend.react
        calls: list[str] = []

        def flaky_react(*, channel: str, ts: str, emoji: str) -> RawAPIDict:
            calls.append(ts)
            if ts == "1.0" and len(calls) == 1:
                msg = "boom"
                raise RuntimeError(msg)
            return original_react(channel=channel, ts=ts, emoji=emoji)

        monkeypatch.setattr(backend, "react", flaky_react)
        report = run_slack_answer_cycle(messaging_resolver=_resolver(backend))

        good.refresh_from_db()
        assert good.answer_kind == "ack"
        assert report.errors >= 1
        _ = bad


class TestClaimIsTakenBeforeTheSideEffect:
    """The unit's CAS is claimed BEFORE any post/dispatch, and released on any failure.

    The claim is what removes a row from ``loop_unreplied()``, so a claim held over a
    side effect that never happened retires the owner's message silently and forever;
    a side effect fired before the claim lets a rival cycle fire it a second time.
    """

    def test_simple_answer_claims_the_unit_before_posting_it(self) -> None:
        row = _row("what's the status?")
        backend = RecordingBackend()
        claimed_at_post: list[bool] = []
        original_post = backend.post_reply

        def observing_post(*, channel: str, ts: str, text: str) -> RawAPIDict:
            claimed_at_post.append(PendingChatInjection.objects.get(pk=row.pk).loop_replied_at is not None)
            return original_post(channel=channel, ts=ts, text=text)

        backend.post_reply = observing_post  # ty: ignore[invalid-assignment]
        with patch(
            "teatree.loop.slack_answer.simple_answer.statusline_for_slack",
            return_value="overlay=acme\nticket=#1\n",
        ):
            run_slack_answer_cycle(messaging_resolver=_resolver(backend))

        assert claimed_at_post == [True]

    def test_a_rival_cycles_claim_stops_this_one_posting_a_second_answer(self) -> None:
        row = _row("what's the status?")
        backend = RecordingBackend()
        row.mark_loop_replied(PendingChatInjection.AnswerKind.SIMPLE)

        with patch(
            "teatree.loop.slack_answer.simple_answer.statusline_for_slack",
            return_value="overlay=acme\nticket=#1\n",
        ):
            run_slack_answer_cycle(messaging_resolver=_resolver(backend))

        assert backend.replies == []

    def test_a_dispatch_that_raises_releases_the_claim_for_the_next_cycle(self) -> None:
        row = _row("fix the failing pipeline")
        backend = RecordingBackend()

        with patch(
            "teatree.loop.slack_answer.cycle.dispatch_work",
            side_effect=RuntimeError("worktree provisioning died"),
        ):
            report = run_slack_answer_cycle(messaging_resolver=_resolver(backend))

        assert report.errors == 1
        row.refresh_from_db()
        assert row.loop_replied_at is None
        assert PendingChatInjection.loop_unreplied().filter(pk=row.pk).exists()

    def test_a_coverage_lookup_that_raises_releases_the_claim(self) -> None:
        row = _row("fix the failing pipeline")
        backend = RecordingBackend()

        with patch(
            "teatree.loop.slack_answer.cycle.find_coverage",
            side_effect=RuntimeError("control-plane read failed"),
        ):
            run_slack_answer_cycle(messaging_resolver=_resolver(backend))

        row.refresh_from_db()
        assert row.loop_replied_at is None


class TestBoundedBatch:
    def test_at_most_ten_rows_per_cycle(self) -> None:
        for i in range(12):
            _row("thanks", ts=f"{i}.0")
        backend = RecordingBackend()

        report = run_slack_answer_cycle(messaging_resolver=_resolver(backend))

        assert report.processed == 10


class TestSelectionOfAQuestionRow:
    """What the cycle's work-queue does and does not select.

    Filed as "the loop selects nothing even when run by hand": a ``question``-kind
    row sat in ``t3 <overlay> pending_chat list`` while ``t3 loop slack-answer run``
    reported ``processed=0``. These are the two falsifying controls. The queue is
    ``loop_replied_at IS NULL`` and nothing else — no age, channel, kind or session
    filter — so an unhandled question IS selected, and a ``processed=0`` on a
    ``question`` row means that row was already handled, never that the query
    skipped it.
    """

    def test_a_pending_question_row_is_selected_and_processed(self) -> None:
        row = _row("where do we stand?")
        backend = RecordingBackend()

        report = run_slack_answer_cycle(messaging_resolver=_resolver(backend))

        assert row.is_question is True
        assert report.processed >= 1
        row.refresh_from_db()
        assert row.loop_replied_at is not None
        assert row.eyes_reacted_at is not None

    def test_an_already_handled_row_is_not_reselected(self) -> None:
        row = _row("where do we stand?")
        assert row.mark_loop_replied(PendingChatInjection.AnswerKind.DELEGATED) is True
        backend = RecordingBackend()

        report = run_slack_answer_cycle(messaging_resolver=_resolver(backend))

        assert report.processed == 0
        assert backend.replies == []
        assert backend.reactions == []


class TestIdleCycleIsSilent:
    """The inverse control: an empty queue reacts to nothing and posts nothing.

    A loop on a 5-minute cadence that says anything at all on an idle tick would
    be muted within a day, so "nothing to do" must be indistinguishable from the
    loop not running at all — from Slack's side.
    """

    def test_empty_queue_processes_nothing_and_posts_nothing(self) -> None:
        backend = RecordingBackend()

        report = run_slack_answer_cycle(messaging_resolver=_resolver(backend))

        assert report.processed == 0
        assert report.dispatched == 0
        assert report.errors == 0
        assert backend.replies == []
        assert backend.reactions == []
        assert Task.objects.count() == 0
