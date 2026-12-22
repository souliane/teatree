"""The per-question re-ask bump — posted where the answer can land.

Each bump must land under its own card: a top-level summary cannot identify which
question a reply answers, and the sole-live-question rung refuses to guess.

The bump rides the row and the mirror thread the
question ALREADY has, under a key carrying the row's own step on a schedule of
hours counted from its first post, capped at one reminder, and it writes no
DeferredQuestion at all — which is the property most of these pin, because the
obvious implementation silently does nothing: ``DeferredQuestion.record`` returns
the EXISTING pending row for a dedupe marker (a pending row IS the mute), so a
re-ask built on ``record()`` posts no message and looks implemented.
"""

import datetime as dt
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from functools import partial
from unittest.mock import MagicMock, patch

from django.test import TestCase
from django.utils import timezone

from teatree.core import notify as notify_module
from teatree.core import notify_question_drains
from teatree.core.models import (
    BotPing,
    DeferredQuestion,
    PendingChatInjection,
    Session,
    Task,
    Ticket,
    TicketDmPost,
    TicketDmThread,
)
from teatree.core.notify_question_drains import reask_escalated_questions
from teatree.core.overlay_loader import get_all_overlays
from tests._owner_channel import ADMIN_CHANNEL, OWNER_DECISION

_CHANNEL = ADMIN_CHANNEL


def _backend(*, ts: str = "1800000000.000000") -> MagicMock:
    backend = MagicMock()
    backend.open_dm.return_value = _CHANNEL
    backend.post_message.return_value = {"ok": True, "ts": ts}
    backend.get_permalink.return_value = "https://acme.slack.com/archives/D-USER/p1800000000000000"
    return backend


def _mirrored(question: str, *, hours_ago: float = 3, escalated: bool = False) -> DeferredQuestion:
    """A pending owner question first posted *hours_ago* hours before now, its Slack ts that instant."""
    posted_at = timezone.now() - dt.timedelta(hours=hours_ago)
    row = DeferredQuestion.record(
        question, session_id="s", slack_channel=_CHANNEL, slack_ts=f"{posted_at.timestamp():.6f}", **OWNER_DECISION
    )
    DeferredQuestion.objects.filter(pk=row.pk).update(created_at=posted_at)
    if escalated:
        row.mark_escalated("pending past the ceiling")
    row.refresh_from_db()
    return row


def _bump(backend: MagicMock, *, now: dt.datetime | None = None) -> tuple[int, int]:
    with (
        patch.object(notify_module, "messaging_from_overlay", return_value=backend),
        patch("teatree.core.owner_dm.card_topics.configured_slack_owner_ids", return_value={"": "U_ME"}),
    ):
        return reask_escalated_questions(user_id="U_ME", backend=backend, now=now)


class TestTheBumpRidesTheExistingRow(TestCase):
    def test_an_overlay_can_withhold_an_operational_row_before_any_bump(self) -> None:
        row = _mirrored("Which route?")
        backend = _backend()
        overlay = next(iter(get_all_overlays().values()))
        with patch.object(overlay, "owner_question_problems", create=True, return_value=["operational recovery"]):
            assert _bump(backend) == (0, 0)

        backend.post_message.assert_not_called()
        row.refresh_from_db()
        assert row.audience == DeferredQuestion.Audience.INTERNAL

    def test_re_asking_records_no_new_question(self) -> None:
        row = _mirrored("Which DB host?")
        before = DeferredQuestion.objects.count()
        slack_ts = row.slack_ts

        assert _bump(_backend()) == (1, 1)

        assert DeferredQuestion.objects.count() == before, "the re-ask minted a row instead of riding the one it has"
        row.refresh_from_db()
        assert row.is_pending
        assert row.slack_ts == slack_ts, "the re-ask overwrote the mirror identity a reply binds on"

    def test_the_bump_lands_in_the_questions_own_thread(self) -> None:
        row = _mirrored("Which DB host?")
        backend = _backend()

        _bump(backend)

        backend.post_message.assert_called_once()
        assert backend.post_message.call_args.kwargs["thread_ts"] == row.slack_ts

    def test_schedule_ticket_bump_stays_in_the_question_mirror(self) -> None:
        ticket = Ticket.objects.create(issue_url="schedule:daily", short_description="Daily")
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")
        posted_at = timezone.now() - dt.timedelta(hours=3)
        row = DeferredQuestion.record(
            "Which route?",
            parked_task=task,
            slack_channel=_CHANNEL,
            slack_ts=f"{posted_at.timestamp():.6f}",
            **OWNER_DECISION,
        )
        backend = _backend()

        assert _bump(backend) == (1, 1)
        assert backend.post_message.call_args.kwargs["thread_ts"] == row.slack_ts

    def test_the_idempotency_key_is_the_cards_reminder_of_that_gap(self) -> None:
        row = _mirrored("Which DB host?", hours_ago=4)

        _bump(_backend())

        assert BotPing.objects.filter(
            idempotency_key=f"reask:{row.stable_notify_ref}:3", status=BotPing.Status.SENT
        ).exists()

    def test_an_unmirrored_row_is_not_a_candidate(self) -> None:
        # No thread to bump into. The first post is the mirror drain's job — it posts at
        # root and stamps the ts this function then rides.
        DeferredQuestion.record("Which DB host?", session_id="s", **OWNER_DECISION)
        backend = _backend()

        assert _bump(backend) == (0, 0)

        backend.post_message.assert_not_called()

    def test_internal_rows_never_reach_the_owner(self) -> None:
        DeferredQuestion.record(
            "I lack the shell tool to proceed.", session_id="s", slack_channel=_CHANNEL, slack_ts="100.0"
        )

        assert _bump(_backend()) == (0, 0)

    def test_a_malformed_slack_ts_anchors_on_the_rows_creation(self) -> None:
        row = DeferredQuestion.record(
            "Which DB host?", session_id="s", slack_channel=_CHANNEL, slack_ts="not-a-ts", **OWNER_DECISION
        )
        DeferredQuestion.objects.filter(pk=row.pk).update(created_at=timezone.now() - dt.timedelta(hours=3))

        assert _bump(_backend()) == (1, 1)


def _owner_wrote_in_thread(
    row: DeferredQuestion,
    *,
    seconds_after_card: int,
    channel: str = _CHANNEL,
    thread_ts: str | None = None,
    user_id: str = "U_ME",
) -> PendingChatInjection:
    reply_ts = f"{float(row.slack_ts) + seconds_after_card:.6f}"
    return PendingChatInjection.objects.create(
        channel=channel,
        slack_ts=reply_ts,
        thread_ts=row.slack_ts if thread_ts is None else thread_ts,
        user_id=user_id,
        text="I answered above",
    )


class TestAnOwnerReplyInTheCardsThreadMutesItsBump(TestCase):
    def test_a_reply_written_after_the_card_in_its_thread_gets_no_bump(self) -> None:
        row = _mirrored("Which DB host?")
        _owner_wrote_in_thread(row, seconds_after_card=60)
        backend = _backend()

        assert _bump(backend) == (0, 1)

        backend.post_message.assert_not_called()

    def test_the_same_card_is_bumped_when_the_owner_wrote_in_another_thread(self) -> None:
        row = _mirrored("Which DB host?")
        _owner_wrote_in_thread(row, seconds_after_card=60, thread_ts="1700000000.000000")
        _owner_wrote_in_thread(row, seconds_after_card=61, thread_ts="")

        assert _bump(_backend()) == (1, 1)

    def test_a_message_older_than_the_card_does_not_mute_it(self) -> None:
        row = _mirrored("Which DB host?")
        _owner_wrote_in_thread(row, seconds_after_card=-60)

        assert _bump(_backend()) == (1, 1)

    def test_a_reply_from_somebody_else_does_not_mute_it(self) -> None:
        row = _mirrored("Which DB host?")
        _owner_wrote_in_thread(row, seconds_after_card=60, user_id="U_SOMEONE_ELSE")

        assert _bump(_backend()) == (1, 1)

    def test_a_ticket_thread_with_no_root_does_not_mute_every_top_level_message(self) -> None:
        row = _mirrored("Which DB host?")
        ticket = Ticket.objects.create(issue_url="https://example.com/i/9")
        thread = TicketDmThread.objects.create(ticket=ticket, channel=_CHANNEL, root_ts="")
        TicketDmPost.objects.create(thread=thread, generation=0, channel=_CHANNEL, slack_ts=row.slack_ts, question=row)
        _owner_wrote_in_thread(row, seconds_after_card=60, thread_ts="")

        assert _bump(_backend()) == (1, 1)

    def test_a_reply_in_another_channel_does_not_mute_it(self) -> None:
        row = _mirrored("Which DB host?")
        _owner_wrote_in_thread(row, seconds_after_card=60, channel="D-OTHER")

        assert _bump(_backend()) == (1, 1)

    def test_only_the_replied_card_is_skipped(self) -> None:
        replied = _mirrored("Which DB host?", hours_ago=3)
        other = _mirrored("Which region?", hours_ago=3.5)
        _owner_wrote_in_thread(replied, seconds_after_card=60)
        backend = _backend()

        assert _bump(backend) == (1, 2)

        assert backend.post_message.call_args.kwargs["thread_ts"] == other.slack_ts

    def test_a_reply_in_the_ticket_thread_that_hosts_the_card_mutes_it(self) -> None:
        row = _mirrored("Which DB host?")
        ticket = Ticket.objects.create(issue_url="https://example.com/i/9")
        thread = TicketDmThread.objects.create(ticket=ticket, channel=_CHANNEL, root_ts="1700000000.000000")
        TicketDmPost.objects.create(thread=thread, generation=0, channel=_CHANNEL, slack_ts=row.slack_ts, question=row)
        _owner_wrote_in_thread(row, seconds_after_card=60, thread_ts=thread.root_ts)

        assert _bump(_backend()) == (0, 1)


class TestTheGapIsTheCadence(TestCase):
    def test_a_card_is_reminded_at_widening_gaps_until_it_is_answered(self) -> None:
        row = _mirrored("Which DB host?", hours_ago=0)
        first_post = timezone.now()
        backend = _backend()
        schedule = [
            (dt.timedelta(minutes=59), 0),
            (dt.timedelta(hours=1), 1),
            (dt.timedelta(hours=1, minutes=30), 0),
            (dt.timedelta(hours=2), 1),
            (dt.timedelta(hours=4), 1),
            (dt.timedelta(hours=7), 1),
            (dt.timedelta(hours=12), 1),
            (dt.timedelta(hours=30), 1),
            (dt.timedelta(hours=31), 0),
        ]

        for after, expected in schedule:
            bumped, _ = _bump(backend, now=first_post + after)
            assert bumped == expected, after

        assert backend.post_message.call_count == 6
        assert {call.kwargs["thread_ts"] for call in backend.post_message.call_args_list} == {row.slack_ts}

    def test_a_second_tick_inside_the_same_gap_posts_nothing(self) -> None:
        _mirrored("Which DB host?", hours_ago=1.5)
        now = timezone.now()
        backend = _backend()

        first, _ = _bump(backend, now=now)
        second, _ = _bump(backend, now=now + dt.timedelta(minutes=5))

        assert (first, second) == (1, 0)
        assert backend.post_message.call_count == 1, "every tick re-bumped the owner"

    def test_a_freshly_mirrored_row_is_not_bumped_on_top_of_its_first_post(self) -> None:
        # The mirror drain has just posted it; step 0 IS that post.
        _mirrored("Which DB host?", hours_ago=0)
        backend = _backend()

        assert _bump(backend) == (0, 1)

        backend.post_message.assert_not_called()

    def test_a_first_post_held_overnight_is_not_bumped_right_after_it_goes_out(self) -> None:
        # Created at 23:00, first posted at 08:00: the clock starts at the POST, not at the row.
        eight = timezone.now().replace(hour=8, minute=0, second=0, microsecond=0)
        row = DeferredQuestion.record(
            "Which DB host?",
            session_id="s",
            slack_channel=_CHANNEL,
            slack_ts=f"{eight.timestamp():.6f}",
            **OWNER_DECISION,
        )
        DeferredQuestion.objects.filter(pk=row.pk).update(created_at=eight - dt.timedelta(hours=9))
        backend = _backend()

        assert _bump(backend, now=eight + dt.timedelta(minutes=1)) == (0, 1)
        assert _bump(backend, now=eight + dt.timedelta(hours=1)) == (1, 1)

    def test_an_old_card_and_a_young_one_each_get_the_reminder_of_their_own_gap(self) -> None:
        young = _mirrored("Young?", hours_ago=33)
        old = _mirrored("Old?", hours_ago=54)

        _bump(_backend())

        keys = set(BotPing.objects.values_list("idempotency_key", flat=True))
        assert keys == {f"reask:{young.stable_notify_ref}:7", f"reask:{old.stable_notify_ref}:8"}

    def test_all_due_questions_are_bumped_in_one_pass_with_time_available(self) -> None:
        for i in range(10):
            _mirrored(f"Widget {i}?", hours_ago=40 - i)
        backend = _backend()

        bumped, candidates = _bump(backend)

        threads = {call.kwargs["thread_ts"] for call in backend.post_message.call_args_list}
        assert (bumped, candidates) == (10, 10)
        assert len(threads) == 10


class TestDueReaskPriority(TestCase):
    def test_escalated_rows_are_bumped_before_younger_ones(self) -> None:
        fresh = [_mirrored(f"Fresh {i}?", hours_ago=1.5) for i in range(5)]
        stale = _mirrored("Stale?", hours_ago=40, escalated=True)
        backend = _backend()

        _bump(backend)

        threads = [call.kwargs["thread_ts"] for call in backend.post_message.call_args_list]
        assert threads[0] == stale.slack_ts
        assert fresh[-1].slack_ts in threads

    def test_the_bump_says_how_long_the_question_has_waited_in_plain_words(self) -> None:
        _mirrored("Which DB host?", hours_ago=12, escalated=True)
        backend = _backend()

        _bump(backend)

        text = backend.post_message.call_args.kwargs["text"]
        assert (
            text == "<@U_ME> Still waiting for your decision; I asked 12 hours ago. Tap an option above, or reply here."
        )


def _opens_after(action: Callable[[], object]) -> Callable[..., AbstractContextManager[bool]]:
    """A ping slot that first does *action*, as another process would between the walk's start and the post."""

    @contextmanager
    def slot(*, deadline: float | None = None) -> Iterator[bool]:
        action()
        yield True

    return slot


class TestTheRowIsReadAgainRightBeforeThePost(TestCase):
    def test_a_card_answered_after_the_walk_began_gets_no_reminder(self) -> None:
        row = _mirrored("Which DB host?", hours_ago=2)
        backend = _backend()
        answer = partial(row.apply_answer, "Use the replica", resolved_via=DeferredQuestion.ResolvedVia.SLACK)

        with patch.object(notify_question_drains, "_question_ping_slot", _opens_after(answer)):
            assert _bump(backend) == (0, 1)

        backend.post_message.assert_not_called()

    def test_a_card_dismissed_after_the_walk_began_gets_no_reminder(self) -> None:
        row = _mirrored("Which DB host?", hours_ago=2)
        backend = _backend()
        dismiss = partial(row.mark_stale, "the work it asked about is done")

        with patch.object(notify_question_drains, "_question_ping_slot", _opens_after(dismiss)):
            assert _bump(backend) == (0, 1)

        backend.post_message.assert_not_called()

    def test_a_reply_written_in_the_cards_thread_after_the_walk_began_gets_no_reminder(self) -> None:
        row = _mirrored("Which DB host?", hours_ago=2)
        backend = _backend()
        write = partial(_owner_wrote_in_thread, row, seconds_after_card=60)

        with patch.object(notify_question_drains, "_question_ping_slot", _opens_after(write)):
            assert _bump(backend) == (0, 1)

        backend.post_message.assert_not_called()
