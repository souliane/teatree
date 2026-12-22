"""CriticDispatch: the idempotent enqueue of the async headless critic.

Mirrors ``AutoReviewDispatch``: one row per ``(ticket, transition, head_sha)`` linking
the claimable headless ``Task(phase="reviewing")`` the worker dispatches. A
re-fire at the same delivered head returns ``None`` (no second critic); the row and its
task share one transaction.
"""

import datetime as dt
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from teatree.core.models import CriticDispatch, CriticVerdict, Task, Ticket
from teatree.core.models.critic_verdict import CriticItemVerdict
from teatree.core.models.per_head_claim import MAX_DISPATCH_ATTEMPTS
from tests.factories import TaskFactory, TicketFactory
from tests.teatree_core._critic_claims import HARNESS_CRASH_ERROR, NON_HARNESS_ERROR, fail_task, saturate_merge_claim

_FORTY_HEX = "a" * 40
HEAD = _FORTY_HEX


class TestCriticDispatchEnqueue(TestCase):
    def test_enqueue_creates_a_headless_reviewing_task(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.DELIVERED)
        row = CriticDispatch.enqueue(
            ticket=ticket, transition="mark_delivered", head_sha=_FORTY_HEX, contract="judge this delivery"
        )
        assert row is not None
        assert row.task is not None
        # Its OWN phase so the result is measured against the critic evidence contract,
        # not the reviewing one (the production dead-path fix). The execution lane is the
        # runtime's routing decision (Task.save), not ours.
        assert row.task.phase == "critic_reviewing"
        assert "judge this delivery" in row.task.execution_reason
        assert row.head_sha == _FORTY_HEX

    def test_enqueue_is_idempotent_per_head(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.DELIVERED)
        first = CriticDispatch.enqueue(ticket=ticket, transition="mark_delivered", head_sha=_FORTY_HEX, contract="c")
        second = CriticDispatch.enqueue(ticket=ticket, transition="mark_delivered", head_sha=_FORTY_HEX, contract="c")
        assert first is not None
        assert second is None  # a second enqueue for the same head arms no new critic
        assert CriticDispatch.objects.filter(ticket=ticket).count() == 1

    def test_a_new_head_arms_a_fresh_critic(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.DELIVERED)
        CriticDispatch.enqueue(ticket=ticket, transition="mark_delivered", head_sha=_FORTY_HEX, contract="c")
        fresh = CriticDispatch.enqueue(ticket=ticket, transition="mark_delivered", head_sha="b" * 40, contract="c")
        assert fresh is not None
        assert CriticDispatch.objects.filter(ticket=ticket).count() == 2


class TestStrandedCriticDispatchIsReArmable(TestCase):
    """#3920: a dead critic must not leave the merge-quality gate unsatisfiable forever."""

    def setUp(self) -> None:
        self.ticket = Ticket.objects.create(issue_url="https://github.com/souliane/teatree/issues/3920")

    def _arm(self) -> CriticDispatch:
        row = CriticDispatch.enqueue(
            ticket=self.ticket, transition="merge", head_sha=HEAD, contract="grade the delivery"
        )
        assert row is not None
        return row

    @staticmethod
    def _expire_claim(row: CriticDispatch) -> None:
        CriticDispatch.objects.filter(pk=row.pk).update(deadline=timezone.now() - dt.timedelta(minutes=1))

    @classmethod
    def _expire(cls, row: CriticDispatch) -> None:
        Task.objects.filter(pk=row.task_id).update(status=Task.Status.FAILED)
        cls._expire_claim(row)

    def test_a_live_claim_still_dedups(self) -> None:
        self._arm()
        assert CriticDispatch.enqueue(ticket=self.ticket, transition="merge", head_sha=HEAD, contract="again") is None
        assert Task.objects.filter(phase="critic_reviewing").count() == 1

    def test_an_expired_claim_whose_critic_is_still_queued_arms_no_second_critic(self) -> None:
        first = self._arm()
        self._expire_claim(first)

        assert CriticDispatch.enqueue(ticket=self.ticket, transition="merge", head_sha=HEAD, contract="again") is None
        assert Task.objects.filter(phase="critic_reviewing").count() == 1
        first.refresh_from_db()
        assert first.attempts == 1

    def test_an_expired_claim_whose_critic_died_re_arms_once(self) -> None:
        first = self._arm()
        self._expire(first)

        again = CriticDispatch.enqueue(
            ticket=self.ticket, transition="merge", head_sha=HEAD, contract="grade the delivery"
        )

        assert again is not None
        assert again.pk == first.pk
        assert again.attempts == 2
        assert again.task is not None
        assert again.task.pk != first.task_id
        assert Task.objects.filter(phase="critic_reviewing").count() == 2

    def test_an_expired_claim_with_budget_left_is_not_saturated(self) -> None:
        # Re-armable, so not the doctor's business: saturation is the END of the
        # retry, not any one dead attempt.
        row = self._arm()
        self._expire(row)

        assert row.attempts < MAX_DISPATCH_ATTEMPTS
        assert CriticDispatch.saturated().count() == 0
        assert CriticDispatch.exhausted().count() == 0

    def test_the_retry_budget_is_bounded_and_surfaces(self) -> None:
        row = self._arm()
        for _ in range(MAX_DISPATCH_ATTEMPTS - 1):
            self._expire(row)
            row = CriticDispatch.enqueue(
                ticket=self.ticket, transition="merge", head_sha=HEAD, contract="grade the delivery"
            )
            assert row is not None
        self._expire(row)

        assert CriticDispatch.enqueue(ticket=self.ticket, transition="merge", head_sha=HEAD, contract="grade") is None
        assert CriticDispatch.saturated().count() == 1

    def test_the_last_attempt_is_not_saturated_while_its_deadline_is_still_live(self) -> None:
        # The final critic is still running and may yet record a verdict, so a
        # spent budget alone is not "nothing will re-arm this head".
        row = self._arm()
        for _ in range(MAX_DISPATCH_ATTEMPTS - 1):
            self._expire(row)
            row = CriticDispatch.enqueue(
                ticket=self.ticket, transition="merge", head_sha=HEAD, contract="grade the delivery"
            )
            assert row is not None

        assert row.attempts == MAX_DISPATCH_ATTEMPTS
        assert row.deadline > timezone.now()
        assert CriticDispatch.saturated().count() == 0
        assert CriticDispatch.exhausted().count() == 0

    def test_a_spent_claim_is_exhausted_once_its_last_critic_is_dead_even_inside_the_pause(self) -> None:
        row = saturate_merge_claim(self.ticket, HEAD, deadline_in=dt.timedelta(minutes=30))

        assert CriticDispatch.saturated().count() == 0
        assert list(CriticDispatch.exhausted()) == [row]

    def test_a_recorded_verdict_is_terminal(self) -> None:
        row = self._arm()
        CriticVerdict.record(
            ticket=self.ticket,
            transition="merge",
            head_sha=HEAD,
            grader_identity="an-independent-critic",
            items=[CriticItemVerdict(slug="scope", status="pass", citation="src/x.py:1")],
        )
        self._expire(row)

        assert CriticDispatch.enqueue(ticket=self.ticket, transition="merge", head_sha=HEAD, contract="grade") is None


class TestHarnessOutageRearm(TestCase):
    """A critic that never got to run must not spend its head's budget for good."""

    def setUp(self) -> None:
        self.ticket = Ticket.objects.create(issue_url="https://github.com/souliane/teatree/issues/2423")

    def _enqueue(self) -> CriticDispatch | None:
        return CriticDispatch.enqueue(ticket=self.ticket, transition="merge", head_sha=HEAD, contract="grade")

    def _critic_tasks(self) -> int:
        return Task.objects.filter(ticket=self.ticket, phase="critic_reviewing").count()

    def test_a_claim_exhausted_only_by_harness_faults_is_re_armed_with_a_fresh_budget(self) -> None:
        stale = saturate_merge_claim(self.ticket, HEAD)
        assert CriticDispatch.saturated().count() == 1

        rearmed = self._enqueue()

        assert rearmed is not None
        assert rearmed.pk == stale.pk
        assert rearmed.attempts == 1
        assert rearmed.deadline > timezone.now()
        assert rearmed.task_id != stale.task_id
        assert rearmed.task.status == Task.Status.PENDING
        assert self._enqueue() is None
        assert self._critic_tasks() == 2
        assert CriticDispatch.saturated().count() == 0

    def test_a_tick_that_read_the_claim_before_another_re_armed_it_does_not_arm_a_second_critic(self) -> None:
        # BEGIN IMMEDIATE serializes real threads before one holds a stale row; only a nested enqueue reaches the CAS.
        saturate_merge_claim(self.ticket, HEAD)
        real_critic_is_active = CriticDispatch.critic_is_active
        winners: list[CriticDispatch | None] = []

        def another_tick_re_arms_first(row: CriticDispatch) -> bool:
            critic_is_active.side_effect = real_critic_is_active
            winners.append(self._enqueue())
            return real_critic_is_active(row)

        with patch.object(
            CriticDispatch, "critic_is_active", side_effect=another_tick_re_arms_first
        ) as critic_is_active:
            loser = self._enqueue()

        (winner,) = winners
        assert winner is not None
        assert loser is None
        assert self._critic_tasks() == 2
        assert CriticDispatch.objects.get(pk=winner.pk).attempts == 1

    def test_one_failure_that_was_not_a_harness_fault_keeps_the_claim_saturated(self) -> None:
        stale = saturate_merge_claim(
            self.ticket, HEAD, errors=(HARNESS_CRASH_ERROR, NON_HARNESS_ERROR, HARNESS_CRASH_ERROR)
        )

        assert self._enqueue() is None

        stale.refresh_from_db()
        assert stale.attempts == MAX_DISPATCH_ATTEMPTS
        assert self._critic_tasks() == 1
        assert CriticDispatch.saturated().count() == 1

    def test_a_claim_whose_deadline_has_not_passed_waits_out_the_pause(self) -> None:
        stale = saturate_merge_claim(self.ticket, HEAD, deadline_in=dt.timedelta(minutes=30))

        assert self._enqueue() is None

        stale.refresh_from_db()
        assert stale.attempts == MAX_DISPATCH_ATTEMPTS
        assert self._critic_tasks() == 1

    def test_a_resolved_claim_is_never_re_armed(self) -> None:
        stale = saturate_merge_claim(self.ticket, HEAD)
        CriticDispatch.objects.filter(pk=stale.pk).update(state=CriticDispatch.State.RESOLVED)

        assert self._enqueue() is None
        assert self._critic_tasks() == 1

    def test_a_re_armed_critic_that_crashes_again_waits_another_pause(self) -> None:
        saturate_merge_claim(self.ticket, HEAD)
        second = self._enqueue()
        assert second is not None
        fail_task(second.task, HARNESS_CRASH_ERROR)
        while second.attempts < MAX_DISPATCH_ATTEMPTS:
            assert CriticDispatch.spend_reopen(second.task)
            second.refresh_from_db()

        assert self._enqueue() is None
        CriticDispatch.objects.filter(pk=second.pk).update(deadline=timezone.now() - dt.timedelta(minutes=1))
        third = self._enqueue()

        assert third is not None
        assert third.attempts == 1
        assert self._critic_tasks() == 3

    def test_a_non_harness_failure_on_an_earlier_task_of_the_claim_keeps_it_saturated(self) -> None:
        first = saturate_merge_claim(self.ticket, HEAD, errors=(NON_HARNESS_ERROR,))
        CriticDispatch.objects.filter(pk=first.pk).update(attempts=1)
        second = self._enqueue()
        assert second is not None
        assert second.task_id != first.task_id
        fail_task(second.task, HARNESS_CRASH_ERROR, HARNESS_CRASH_ERROR)
        CriticDispatch.objects.filter(pk=second.pk).update(
            attempts=MAX_DISPATCH_ATTEMPTS, deadline=timezone.now() - dt.timedelta(minutes=1)
        )

        assert self._enqueue() is None

        second.refresh_from_db()
        assert second.attempts == MAX_DISPATCH_ATTEMPTS
        assert self._critic_tasks() == 2

    def test_a_failure_from_before_the_claim_existed_does_not_hold_it_saturated(self) -> None:
        earlier = CriticDispatch.enqueue(ticket=self.ticket, transition="delivery", head_sha="b" * 40, contract="grade")
        assert earlier is not None
        fail_task(earlier.task, NON_HARNESS_ERROR)
        Task.objects.filter(pk=earlier.task_id).update(created_at=timezone.now() - dt.timedelta(hours=1))
        CriticDispatch.objects.filter(pk=earlier.pk).update(dispatched_at=timezone.now() - dt.timedelta(hours=1))
        saturate_merge_claim(self.ticket, HEAD)

        assert self._enqueue() is not None

    def test_a_non_harness_failure_on_another_tickets_critic_does_not_hold_it_saturated(self) -> None:
        saturate_merge_claim(self.ticket, HEAD)
        stranger = CriticDispatch.enqueue(
            ticket=TicketFactory(), transition="merge", head_sha="b" * 40, contract="grade"
        )
        assert stranger is not None
        fail_task(stranger.task, NON_HARNESS_ERROR)

        assert self._enqueue() is not None

    def test_a_non_harness_failure_on_a_non_critic_task_of_the_ticket_does_not_hold_it_saturated(self) -> None:
        saturate_merge_claim(self.ticket, HEAD)
        fail_task(TaskFactory(ticket=self.ticket, phase="coding"), NON_HARNESS_ERROR)

        assert self._enqueue() is not None
