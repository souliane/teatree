"""A ticket with a recorded wait gets no new phase task until the wait expires."""

import datetime as dt
from io import StringIO
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from teatree.agents.attempt_recorder import record_result_envelope
from teatree.core.factory.phase_task_mint import create_phase_task
from teatree.core.models import Session, Task, Ticket
from teatree.core.models.errors import InvalidTransitionError, TaskMintRefusedError
from teatree.core.task_claim_refusal import unclaimable_reason
from tests.teatree_core._self_review_helpers import author_ticket, self_review_result


def _wait(ticket: Ticket, *, hours: int = 4) -> dt.datetime:
    until = timezone.now() + dt.timedelta(hours=hours)
    reason = ("--reason", "the vendor answers")
    call_command("ticket", "wait", str(ticket.pk), *reason, "--until", until.isoformat(), stdout=StringIO())
    ticket.refresh_from_db()
    return until


class TestARecordedWaitStopsTheMint(TestCase):
    def test_a_direct_claim_on_a_stale_task_respects_a_new_wait(self) -> None:
        ticket = author_ticket()
        task = create_phase_task(ticket, phase="reviewing", agent_id="review", reason="check the work")
        stale_task = Task.objects.select_related("ticket").get(pk=task.pk)
        until = _wait(ticket)

        with pytest.raises(InvalidTransitionError, match="waits until"):
            stale_task.claim(claimed_by="worker")
        task.refresh_from_db()
        assert task.status == Task.Status.PENDING

        with patch("django.utils.timezone.now", return_value=until + dt.timedelta(seconds=1)):
            stale_task.claim(claimed_by="worker")
        task.refresh_from_db()
        assert (task.status, task.claimed_by) == (Task.Status.CLAIMED, "worker")

    def test_a_task_queued_before_the_wait_remains_pending_until_the_wait_expires(self) -> None:
        ticket = author_ticket()
        task = create_phase_task(ticket, phase="reviewing", agent_id="review", reason="check the work")
        queue = Task.objects.filter(pk=task.pk)
        assert queue.claimable().exists()
        until = _wait(ticket)

        assert queue.claim_next_pending(claimed_by="worker") is None
        assert not queue.claimable().exists()
        assert not queue.waiting_for_admission().exists()
        assert "waits until" in unclaimable_reason(task.pk)
        task.refresh_from_db()
        assert task.status == Task.Status.PENDING

        with patch("django.utils.timezone.now", return_value=until + dt.timedelta(seconds=1)):
            assert queue.claim_next_pending(claimed_by="worker") == task
        task.refresh_from_db()
        assert (task.status, task.claimed_by) == (Task.Status.CLAIMED, "worker")

    def test_queue_listings_read_the_wait_when_evaluated(self) -> None:
        ticket = author_ticket()
        task = create_phase_task(ticket, phase="reviewing", agent_id="review", reason="check the work")
        queue = Task.objects.filter(pk=task.pk)
        assert queue.claimable().exists()
        assert queue.waiting_for_admission().exists()

        before_wait = (queue.claimable(), queue.waiting_for_admission())
        until = _wait(ticket)
        while_waiting = (queue.claimable(), queue.waiting_for_admission())
        for listing in before_wait:
            assert not listing.exists()

        assert ticket.release_wait(set_before=until)
        for listing in while_waiting:
            assert listing.exists()

    def test_queue_listings_use_the_time_the_query_runs(self) -> None:
        ticket = author_ticket()
        task = create_phase_task(ticket, phase="reviewing", agent_id="review", reason="check the work")
        queue = Task.objects.filter(pk=task.pk)
        until = timezone.now() - dt.timedelta(minutes=1)
        with patch("django.utils.timezone.now", return_value=until - dt.timedelta(minutes=1)):
            recorded = ticket.record_wait("waiting for a reply", until=until, set_by="example")
            assert ticket.active_wait() == recorded
            while_waiting = (queue.claimable(), queue.waiting_for_admission())

        for listing in while_waiting:
            assert listing.exists()
        ticket.refresh_from_db()
        assert ticket.wait_until() == until

    def test_a_stale_release_preserves_a_wait_renewed_after_the_answer(self) -> None:
        ticket = author_ticket()
        now = timezone.now()
        answered_at = now + dt.timedelta(seconds=1)
        until = now + dt.timedelta(hours=1)
        with patch("django.utils.timezone.now", return_value=now):
            ticket.record_wait("awaiting the start answer", until=until, set_by="example")
        stale_ticket = Ticket.objects.get(pk=ticket.pk)
        with patch("django.utils.timezone.now", return_value=answered_at + dt.timedelta(seconds=1)):
            renewal = ticket.record_wait("awaiting a fresh decision", until=until, set_by="example")

        assert not stale_ticket.release_wait(set_before=answered_at)
        ticket.refresh_from_db()
        assert ticket.active_wait(now) == renewal

    def test_a_stale_ticket_can_release_a_saved_wait_older_than_the_answer(self) -> None:
        ticket = author_ticket()
        stale_ticket = Ticket.objects.get(pk=ticket.pk)
        until = _wait(ticket)

        assert stale_ticket.release_wait(set_before=until)
        assert not stale_ticket.release_wait(set_before=until)
        ticket.refresh_from_db()
        assert ticket.active_wait() is None

    def test_an_inapplicable_release_preserves_legacy_ticket_data(self) -> None:
        ticket = author_ticket()
        legacy_extra = ["legacy data"]
        Ticket.objects.filter(pk=ticket.pk).update(extra=legacy_extra)

        assert not ticket.release_wait(set_before=timezone.now())
        ticket.refresh_from_db()
        assert ticket.extra == legacy_extra

    def test_listing_and_claim_agree_on_a_saved_non_utc_wait(self) -> None:
        ticket = author_ticket()
        task = create_phase_task(ticket, phase="reviewing", agent_id="review", reason="check the work")
        queue = Task.objects.filter(pk=task.pk)
        offset = dt.timezone(dt.timedelta(hours=20, minutes=30, seconds=15))
        until = (timezone.now() + dt.timedelta(hours=1)).astimezone(offset)
        ticket.record_wait("waiting for a reply", until=until, set_by="example")

        assert not queue.claimable().exists()
        assert not queue.waiting_for_admission().exists()
        with pytest.raises(InvalidTransitionError, match="waits until"):
            task.claim(claimed_by="worker")

        expired = (timezone.now() - dt.timedelta(hours=1)).astimezone(offset)
        ticket.record_wait("waiting for a reply", until=expired, set_by="example")
        assert queue.claimable().exists()
        assert queue.waiting_for_admission().exists()
        task.claim(claimed_by="worker")
        task.refresh_from_db()
        assert (task.status, task.claimed_by) == (Task.Status.CLAIMED, "worker")

    def test_malformed_waits_do_not_break_or_block_listings(self) -> None:
        ticket = author_ticket()
        task = create_phase_task(ticket, phase="reviewing", agent_id="review", reason="check the work")
        queue = Task.objects.filter(pk=task.pk)
        future = (timezone.now() + dt.timedelta(hours=1)).isoformat()
        for wait in (
            {"reason": "legacy wait", "until": "2050-02-31T12:00:00+00:00"},
            {"reason": "missing offset", "until": "2050-02-20T12:00:00"},
            {"reason": " \t", "until": future},
            {"reason": ["legacy entry"], "until": future},
        ):
            with self.subTest(wait=wait):
                Ticket.objects.filter(pk=ticket.pk).update(extra={**ticket.extra, "recorded_wait": wait})
                assert queue.claimable().exists()
                assert queue.waiting_for_admission().exists()

    def test_a_scheduler_with_a_stale_ticket_cannot_mint_during_a_new_wait(self) -> None:
        ticket = author_ticket()
        stale_ticket = Ticket.objects.get(pk=ticket.pk)
        until = _wait(ticket)

        with pytest.raises(TaskMintRefusedError, match="waits until"):
            create_phase_task(stale_ticket, phase="reviewing", agent_id="review", reason="do the work")
        assert not ticket.tasks.exists()

        with patch("django.utils.timezone.now", return_value=until + dt.timedelta(seconds=1)):
            assert create_phase_task(stale_ticket, phase="reviewing", agent_id="review", reason="do the work").pk

    def test_no_coding_testing_reviewing_or_debugging_task_is_minted_while_it_stands(self) -> None:
        ticket = author_ticket()
        until = _wait(ticket)

        for phase in ("coding", "testing", "reviewing", "debugging"):
            with self.subTest(phase=phase), pytest.raises(TaskMintRefusedError, match="waits until"):
                create_phase_task(ticket, phase=phase, agent_id=phase, reason="do the work")
        assert not ticket.tasks.exists()

        with patch("django.utils.timezone.now", return_value=until + dt.timedelta(seconds=1)):
            assert create_phase_task(ticket, phase="reviewing", agent_id="review", reason="do the work").pk

    def test_a_hold_recorded_under_the_wait_completes_and_queues_no_rework(self) -> None:
        ticket = author_ticket()
        review = Task.objects.create(
            ticket=ticket, session=Session.objects.create(ticket=ticket, agent_id="review"), phase="reviewing"
        )
        review.claim(claimed_by="self-reviewer")
        until = _wait(ticket)

        with patch.object(Ticket, "has_shippable_diff", return_value=True):
            record_result_envelope(review, self_review_result("hold"), phase="reviewing")

        review.refresh_from_db()
        assert review.status == Task.Status.COMPLETED
        assert not ticket.tasks.filter(phase="coding").exists()

        later = until + dt.timedelta(seconds=1)
        with (
            patch("django.utils.timezone.now", return_value=later),
            patch.object(Ticket, "has_shippable_diff", return_value=True),
        ):
            Task.objects.filter(ticket=ticket).replay_orphaned_transitions()
        assert ticket.tasks.filter(phase="coding", parent_task=review).exists()
