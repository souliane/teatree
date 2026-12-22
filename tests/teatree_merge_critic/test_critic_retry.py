import itertools
from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from teatree.core.factory.halted_retries import halted_retry_signals
from teatree.core.modelkit.task_failure_taxonomy import HALT_STAMP
from teatree.core.models import CriticDispatch, CriticVerdict, Loop, Session, Task, TaskAttempt, Ticket
from teatree.core.models.per_head_claim import MAX_DISPATCH_ATTEMPTS
from teatree.core.repair_loop import max_phase_iterations
from teatree.loop.transient_requeue import requeue_transient_failed
from teatree.merge_critic.critic_retry import PARKED_REARM_DELAY, parked_critic, release_parked_critic
from tests._repeat_window_kit import before_the_repeat_window

_HEAD = "a" * 40
_CRASH = (
    'Traceback (most recent call last):\n  File "critic_verdict.py", line 163, in record\n'
    "django.db.utils.OperationalError: canceling statement due to lock timeout"
)
_ticket_numbers = itertools.count(1)


class _CriticFixture(TestCase):
    def setUp(self) -> None:
        # each flush drops the migration-seeded loops, and the sweep refuses to run while none is admitted
        Loop.objects.create(name="critic_retry", script="src/teatree/loops/x/loop.py", delay_seconds=60, enabled=True)
        self.ticket = Ticket.objects.create(
            issue_url=f"https://example.invalid/work_items/{next(_ticket_numbers)}", overlay="t3-teatree"
        )

    def _armed_critic(self) -> CriticDispatch:
        dispatch = CriticDispatch.enqueue(ticket=self.ticket, transition="merge", head_sha=_HEAD, contract="judge it")
        assert dispatch is not None
        return dispatch

    @staticmethod
    def _crash(task: Task, *, error: str = _CRASH, earlier_attempts: int = 0) -> Task:
        task.claim(claimed_by="loop-slot")
        # The earlier attempts spend the phase budget from before the window, so the kind's retry bound stays unspent.
        for _ in range(earlier_attempts):
            TaskAttempt.objects.create(task=task, exit_code=1, error=error, ended_at=before_the_repeat_window())
        TaskAttempt.objects.create(task=task, exit_code=1, error=error)
        task.fail_claimed(reason=error)
        return Task.objects.get(pk=task.pk)

    def _status(self, task: Task) -> str:
        return Task.objects.get(pk=task.pk).status

    def _attempts(self, dispatch: CriticDispatch) -> int:
        return CriticDispatch.objects.get(pk=dispatch.pk).attempts

    def _escalations(self) -> int:
        return len(halted_retry_signals().signals)


class TestACrashedCriticIsReopenedWithinItsDispatchBudget(_CriticFixture):
    def test_a_spent_ticket_phase_budget_does_not_stop_the_reopen(self) -> None:
        dispatch = self._armed_critic()
        self._crash(dispatch.task, earlier_attempts=max_phase_iterations() + 1)

        assert requeue_transient_failed() == 1

        assert self._status(dispatch.task) == Task.Status.PENDING
        assert self._attempts(dispatch) == 2
        assert self._escalations() == 0

    def test_every_dispatch_attempt_is_a_reopen_until_the_budget_is_spent(self) -> None:
        dispatch = self._armed_critic()

        for expected_attempts in range(2, MAX_DISPATCH_ATTEMPTS + 1):
            self._crash(Task.objects.get(pk=dispatch.task_id), earlier_attempts=max_phase_iterations() + 1)
            assert requeue_transient_failed() == 1
            assert self._attempts(dispatch) == expected_attempts

        assert self._status(dispatch.task) == Task.Status.PENDING

    def test_the_spent_dispatch_budget_escalates_once_and_does_not_reopen(self) -> None:
        dispatch = self._armed_critic()
        CriticDispatch.objects.filter(pk=dispatch.pk).update(attempts=MAX_DISPATCH_ATTEMPTS)
        task = self._crash(dispatch.task)

        assert requeue_transient_failed() == 0
        assert requeue_transient_failed() == 0

        assert self._status(task) == Task.Status.FAILED
        assert HALT_STAMP in Task.objects.get(pk=task.pk).execution_reason
        assert self._escalations() == 1
        assert self._attempts(dispatch) == MAX_DISPATCH_ATTEMPTS


class TestAParkedCriticTheKeystoneReArmsDiesAgain(_CriticFixture):
    def _spend_the_dispatch_budget(self, dispatch: CriticDispatch) -> None:
        for _ in range(MAX_DISPATCH_ATTEMPTS):
            self._crash(Task.objects.get(pk=CriticDispatch.objects.get(pk=dispatch.pk).task_id))
            requeue_transient_failed()

    def _re_arm(self, dispatch: CriticDispatch) -> CriticDispatch:
        CriticDispatch.objects.filter(pk=dispatch.pk).update(
            deadline=timezone.now() - PARKED_REARM_DELAY - timedelta(minutes=1)
        )
        assert release_parked_critic(self.ticket, _HEAD)
        armed = CriticDispatch.enqueue(ticket=self.ticket, transition="merge", head_sha=_HEAD, contract="again")
        assert armed is not None
        return armed

    def test_the_same_failure_on_a_re_armed_critic_escalates_nothing_more(self) -> None:
        dispatch = self._armed_critic()
        self._spend_the_dispatch_budget(dispatch)
        assert self._escalations() == 1

        armed = self._re_arm(dispatch)
        self._crash(Task.objects.get(pk=armed.task_id))

        assert requeue_transient_failed() == 0
        assert self._escalations() == 1

    def test_a_different_failure_on_a_re_armed_critic_is_a_different_escalation(self) -> None:
        dispatch = self._armed_critic()
        self._spend_the_dispatch_budget(dispatch)

        armed = self._re_arm(dispatch)
        self._crash(Task.objects.get(pk=armed.task_id), error="OSError: no space left on device")
        requeue_transient_failed()

        assert self._escalations() == 2


class TestAResolvedDispatchIsNeverParked(_CriticFixture):
    def test_a_verdict_that_resolved_it_ends_the_parking_however_many_attempts_it_took(self) -> None:
        dispatch = self._armed_critic()
        CriticDispatch.objects.filter(pk=dispatch.pk).update(
            attempts=MAX_DISPATCH_ATTEMPTS, state=CriticDispatch.State.RESOLVED
        )
        Task.objects.filter(pk=dispatch.task_id).update(status=Task.Status.FAILED)

        assert parked_critic(self.ticket, _HEAD) is None


class TestACrashedCriticWhoseVerdictLandedIsRetired(_CriticFixture):
    def test_it_is_not_reopened_escalated_or_replaced(self) -> None:
        dispatch = self._armed_critic()
        task = self._crash(dispatch.task, earlier_attempts=max_phase_iterations() + 1)
        CriticVerdict.record_from_envelope(
            ticket=self.ticket,
            transition="merge",
            head_sha=_HEAD,
            envelope={
                "grader_identity": "critic-agent-7",
                "items": [{"slug": "test_value", "status": "pass", "citation": "t::n"}],
            },
        )

        assert requeue_transient_failed() == 0
        assert requeue_transient_failed() == 0

        assert self._status(task) == Task.Status.FAILED
        assert self._escalations() == 0
        assert self._attempts(dispatch) == 1
        assert Task.objects.filter(ticket=self.ticket, phase="critic_reviewing").count() == 1


class TestACriticTheDispatchMovedPastIsParked(_CriticFixture):
    def test_a_rearmed_dispatch_leaves_one_active_critic_and_no_escalation(self) -> None:
        dispatch = self._armed_critic()
        stale = self._crash(dispatch.task, earlier_attempts=max_phase_iterations() + 1)
        CriticDispatch.objects.filter(pk=dispatch.pk).update(deadline=timezone.now() - timedelta(minutes=1))
        assert CriticDispatch.enqueue(ticket=self.ticket, transition="merge", head_sha=_HEAD, contract="again")

        assert requeue_transient_failed() == 0

        active = Task.objects.filter(ticket=self.ticket, phase="critic_reviewing", status=Task.Status.PENDING)
        assert active.count() == 1
        assert active.get().pk != stale.pk
        assert self._status(stale) == Task.Status.FAILED
        assert self._escalations() == 0

    def test_a_stale_critic_whose_successor_is_not_active_is_parked_not_escalated(self) -> None:
        dispatch = self._armed_critic()
        stale = self._crash(dispatch.task, earlier_attempts=max_phase_iterations() + 1)
        CriticDispatch.objects.filter(pk=dispatch.pk).update(deadline=timezone.now() - timedelta(minutes=1))
        successor = CriticDispatch.enqueue(ticket=self.ticket, transition="merge", head_sha=_HEAD, contract="again")
        assert successor is not None
        Task.objects.filter(pk=successor.task_id).update(status=Task.Status.COMPLETED)

        assert requeue_transient_failed() == 0

        assert self._status(stale) == Task.Status.FAILED
        assert self._escalations() == 0


class TestOtherFailedTasksKeepCoresRouting(_CriticFixture):
    def _coding_task(self) -> Task:
        return Task.objects.create(
            ticket=self.ticket, session=Session.objects.create(ticket=self.ticket, agent_id="coding"), phase="coding"
        )

    def test_a_non_critic_crash_past_the_budget_is_escalated_not_reopened(self) -> None:
        task = self._crash(self._coding_task(), earlier_attempts=max_phase_iterations() + 1)

        assert requeue_transient_failed() == 0

        assert self._status(task) == Task.Status.FAILED
        assert self._escalations() == 1

    def test_a_non_critic_crash_within_the_budget_is_reopened(self) -> None:
        task = self._crash(self._coding_task())

        assert requeue_transient_failed() == 1

        assert self._status(task) == Task.Status.PENDING

    def test_a_critic_failure_core_treats_as_deterministic_keeps_its_routing(self) -> None:
        for error in ("grader is the maker", "merge critic NIT has no attributable pull request URL"):
            with self.subTest(error=error):
                self.ticket = Ticket.objects.create(
                    issue_url=f"https://example.invalid/work_items/{next(_ticket_numbers)}", overlay="t3-teatree"
                )
                dispatch = self._armed_critic()
                task = self._crash(dispatch.task, error=f"critic verdict recording refused: {error}")

                requeue_transient_failed()

                assert self._status(task) == Task.Status.FAILED
                assert self._attempts(dispatch) == 1


_COMMENT_REFUSAL = (
    "critic verdict recording refused: comment check — the comment on src/teatree/ops/management/commands/example.py:8 — "
    "comment bloat: it carries project chatter (an @handle, a Slack ts, or a tracker id with coordination); "
    "revise the NIT and retry this head"
)


class TestARefusedCriticNitIsCorrectedOnce(_CriticFixture):
    @staticmethod
    def _refuse(task: Task, *, error: str = _COMMENT_REFUSAL, earlier_attempts: int = 0) -> None:
        task.claim(claimed_by="loop-slot")
        for _ in range(earlier_attempts):
            TaskAttempt.objects.create(task=task, exit_code=0)
        attempt = TaskAttempt.objects.create(
            task=task, exit_code=0, error=error, agent_session_id="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        )
        assert attempt.outcome == TaskAttempt.Outcome.REFUSAL
        task.fail_claimed(reason=error)

    def test_the_refused_nit_is_revised_once_in_the_same_conversation(self) -> None:
        dispatch = self._armed_critic()
        self._refuse(dispatch.task)

        assert requeue_transient_failed() == 1

        task = Task.objects.get(pk=dispatch.task_id)
        assert task.status == Task.Status.PENDING
        assert task.session_continuation == Task.SessionContinuation.SELF
        assert "[auto-corrective-retry]" in task.execution_reason
        assert "complete critic_verdict" in task.execution_reason
        assert _COMMENT_REFUSAL in task.execution_reason
        assert HALT_STAMP not in task.execution_reason
        assert self._attempts(dispatch) == 2
        assert self._escalations() == 0

    def test_the_phase_budget_does_not_stop_the_revision(self) -> None:
        dispatch = self._armed_critic()
        self._refuse(dispatch.task, earlier_attempts=max_phase_iterations())

        assert requeue_transient_failed() == 1

        assert self._status(dispatch.task) == Task.Status.PENDING
        assert self._attempts(dispatch) == 2

    def test_a_second_refusal_of_the_revised_verdict_is_halted(self) -> None:
        dispatch = self._armed_critic()
        self._refuse(dispatch.task)
        assert requeue_transient_failed() == 1
        self._refuse(Task.objects.get(pk=dispatch.task_id))

        assert requeue_transient_failed() == 0

        assert HALT_STAMP in Task.objects.get(pk=dispatch.task_id).execution_reason
        assert self._attempts(dispatch) == 2
        assert self._escalations() == 1

    def test_a_spent_dispatch_budget_halts_the_revision(self) -> None:
        dispatch = self._armed_critic()
        CriticDispatch.objects.filter(pk=dispatch.pk).update(attempts=MAX_DISPATCH_ATTEMPTS)
        self._refuse(dispatch.task)

        assert requeue_transient_failed() == 0

        assert self._status(dispatch.task) == Task.Status.FAILED
        assert HALT_STAMP in Task.objects.get(pk=dispatch.task_id).execution_reason
        assert self._attempts(dispatch) == MAX_DISPATCH_ATTEMPTS

    def test_a_comment_refusal_outside_the_critic_phase_gets_no_nit_note(self) -> None:
        task = Task.objects.create(
            ticket=self.ticket,
            phase="coding",
            session=Session.objects.create(ticket=self.ticket, agent_id="coder"),
        )
        self._refuse(task, error="recording refused: comment check — project chatter")

        assert requeue_transient_failed() == 0

        reason = Task.objects.get(pk=task.pk).execution_reason
        assert HALT_STAMP in reason
        assert "complete critic_verdict" not in reason
