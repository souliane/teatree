import datetime as dt

import pytest
from django.utils import timezone

from teatree.agents.interruption_noop import record_noop_over_completed_row
from teatree.core.modelkit.task_failure_taxonomy import HALT_STAMP
from teatree.core.models import DeferredQuestion, DeferredQuestionAudit, Session, Task, TaskAttempt, Ticket
from teatree.core.models.task_handoff import park_for_user_input
from teatree.core.worktree.checkout_fence import park_task_checkout
from teatree.loop.question_drain import Verdict, drain_pending_questions, question_reachability
from teatree.loop.transient_requeue import escalation_marker, requeue_transient_failed

pytestmark = pytest.mark.django_db

FAILURE = "result_error: no terminal ResultMessage"
ATTEMPT_FIELDS = {"success": (0, ""), "refusal": (0, "envelope refusal"), "crash": (1, FAILURE)}
KEPT_BY_STATE_ONLY = {"subject_terminal": Verdict.KEEP}
OWNER_STOP = {"summary": "blocked", "needs_user_input": True, "user_input_reason": "Which branch should I use?"}


def _ago(hours: float) -> dt.datetime:
    return timezone.now() - dt.timedelta(hours=hours)


def _ticket(pk: int, state: str = Ticket.State.WORK_STARTED) -> Ticket:
    return Ticket.objects.create(pk=pk, role=Ticket.Role.AUTHOR, state=state)


def _task(ticket: Ticket, phase: str = "coding", status: str = Task.Status.COMPLETED) -> Task:
    session = Session.objects.create(ticket=ticket, agent_id=phase)
    return Task.objects.create(ticket=ticket, session=session, phase=phase, status=status)


def _attempt(task: Task, kind: str, *, hours_ago: float, result: dict[str, object] | None = None) -> TaskAttempt:
    exit_code, error = ATTEMPT_FIELDS[kind]
    at = _ago(hours_ago)
    attempt = TaskAttempt.objects.create(task=task, ended_at=at, exit_code=exit_code, error=error, result=result or {})
    TaskAttempt.objects.filter(pk=attempt.pk).update(started_at=at)
    return attempt


def _restamp(attempt: TaskAttempt, *, hours_ago: float) -> None:
    TaskAttempt.objects.filter(pk=attempt.pk).update(started_at=_ago(hours_ago))


def _owner_stop(ticket: Ticket, *, hours_ago: float = 3) -> tuple[Task, DeferredQuestion]:
    task = _task(ticket)
    _attempt(task, "success", hours_ago=hours_ago, result=OWNER_STOP)
    park_for_user_input(task)
    return task, DeferredQuestion.objects.get(parked_task=task)


def _failed_lane(ticket: Ticket, phase: str = "coding") -> Task:
    task = _task(ticket, phase, status=Task.Status.FAILED)
    _attempt(task, "crash", hours_ago=6)
    _attempt(task, "crash", hours_ago=5)
    Task.objects.filter(pk=task.pk).update(status=Task.Status.FAILED)
    return task


def _escalate() -> DeferredQuestion:
    assert requeue_transient_failed() == 0
    assert not Task.objects.filter(status=Task.Status.FAILED).exclude(execution_reason__contains=HALT_STAMP)
    for halted in Task.objects.filter(execution_reason__contains=HALT_STAMP).select_related("session"):
        DeferredQuestion.record(
            "Auto-retry halted. How should it proceed?",
            task_session=halted.session,
            dedupe_marker=escalation_marker(halted),
        )
    return DeferredQuestion.objects.get(dedupe_marker__startswith="repair-halt:")


def _halted(ticket_pk: int, phase: str = "coding") -> tuple[Ticket, DeferredQuestion]:
    ticket = _ticket(ticket_pk)
    _failed_lane(ticket, phase)
    return ticket, _escalate()


def _stuck_redispatch_halt(
    ticket_pk: int, *, success_hours_ago: float, success_phase: str = "coding"
) -> DeferredQuestion:
    ticket = _ticket(ticket_pk)
    _failed_lane(ticket)
    question = DeferredQuestion.record("halted", dedupe_marker=f"stuck-redispatch-halt:{ticket.pk}")
    _attempt(_task(ticket, success_phase), "success", hours_ago=success_hours_ago)
    return question


def _decisions(question: DeferredQuestion) -> dict[str, Verdict]:
    return next(reach for reach in question_reachability() if reach.question_id == question.pk).decisions


def _drain_resolver(question: DeferredQuestion) -> str:
    return DeferredQuestionAudit.objects.get(question=question).resolver_id


def _assert_drained_by(question: DeferredQuestion, resolver: str) -> None:
    assert drain_pending_questions().drained >= 1
    question.refresh_from_db()
    assert not question.is_pending
    assert _drain_resolver(question) == resolver


def _assert_kept(question: DeferredQuestion) -> None:
    assert _decisions(question) == KEPT_BY_STATE_ONLY
    drain_pending_questions()
    question.refresh_from_db()
    assert question.is_pending


class TestARecoveredLaneClearsItsRepairHalt:
    def test_a_success_after_the_latest_failure_drains_the_row(self) -> None:
        ticket, question = _halted(9_001)
        _attempt(_task(ticket), "success", hours_ago=3)

        assert _decisions(question)["repair_halt_recovered"] == Verdict.DRAIN
        _assert_drained_by(question, "repair_halt_recovered")

    def test_a_success_from_a_lower_pk_sibling_that_finished_after_the_halted_task_counts(self) -> None:
        ticket = _ticket(9_002)
        sibling = _task(ticket)
        halted = _failed_lane(ticket)
        question = _escalate()
        _attempt(sibling, "success", hours_ago=3)

        assert sibling.pk < halted.pk
        _assert_drained_by(question, "repair_halt_recovered")

    @pytest.mark.parametrize(("halt_phase", "success_phase"), [("review", "reviewing"), ("reviewing", "review")])
    def test_a_differently_spelled_phase_is_the_same_lane(self, halt_phase: str, success_phase: str) -> None:
        ticket, question = _halted(9_003, halt_phase)
        _attempt(_task(ticket, success_phase), "success", hours_ago=3)

        _assert_drained_by(question, "repair_halt_recovered")

    def test_an_owner_audience_row_is_not_recovered_automatically(self) -> None:
        ticket, question = _halted(9_004)
        DeferredQuestion.objects.filter(pk=question.pk).update(audience=DeferredQuestion.Audience.ADMIN_QUESTION)
        _attempt(_task(ticket), "success", hours_ago=3)

        assert "repair_halt_recovered" not in _decisions(question)
        drain_pending_questions()
        question.refresh_from_db()
        assert question.is_pending

    def test_a_success_that_says_it_needs_no_user_input_counts(self) -> None:
        ticket, question = _halted(9_005)
        _attempt(_task(ticket), "success", hours_ago=3, result={"summary": "done", "needs_user_input": False})

        _assert_drained_by(question, "repair_halt_recovered")

    def test_the_resumed_task_of_an_answered_owner_stop_clears_the_halt(self) -> None:
        ticket, question = _halted(9_006)
        asked, asked_question = _owner_stop(ticket)
        DeferredQuestion.consume(asked_question.pk, answer="use main")
        resumed = _task(ticket)
        Task.objects.filter(pk=resumed.pk).update(parent_task=asked)
        _attempt(resumed, "success", hours_ago=2, result={"summary": "done", "needs_user_input": False})

        _assert_drained_by(question, "repair_halt_recovered")

    def test_a_checkout_park_after_the_recovering_success_is_not_a_new_failure(self) -> None:
        ticket, question = _halted(9_046)
        _attempt(_task(ticket), "success", hours_ago=3)
        parked = park_task_checkout(_task(ticket, status=Task.Status.PENDING), reason="checkout busy")
        _restamp(parked, hours_ago=1)

        assert parked.outcome == TaskAttempt.Outcome.PARKED
        _assert_drained_by(question, "repair_halt_recovered")


class TestEveryRaisingTicketMustBeSettledOrRecovered:
    def test_every_subject_recovered_drains(self) -> None:
        first = _ticket(9_010)
        second = _ticket(9_011)
        _failed_lane(first)
        _failed_lane(second)
        question = _escalate()
        _attempt(_task(first), "success", hours_ago=3)
        _attempt(_task(second), "success", hours_ago=3)

        _assert_drained_by(question, "repair_halt_recovered")

    def test_a_recovered_subject_beside_a_settled_one_drains(self) -> None:
        recovered = _ticket(9_012)
        settled = _ticket(9_013)
        _failed_lane(recovered)
        _failed_lane(settled)
        question = _escalate()
        _attempt(_task(recovered), "success", hours_ago=3)
        Ticket.objects.filter(pk=settled.pk).update(state=Ticket.State.MERGED)

        _assert_drained_by(question, "repair_halt_recovered")

    def test_a_live_subject_that_never_recovered_keeps_the_row_even_when_another_did(self) -> None:
        recovered = _ticket(9_014)
        stuck = _ticket(9_015)
        _failed_lane(recovered)
        _failed_lane(stuck)
        question = _escalate()
        _attempt(_task(recovered), "success", hours_ago=3)

        _assert_kept(question)

    def test_all_subjects_settled_with_none_recovered_drain_as_subject_terminal(self) -> None:
        tickets = [_ticket(9_016), _ticket(9_017)]
        for ticket in tickets:
            _failed_lane(ticket)
        question = _escalate()
        Ticket.objects.filter(pk__in=[t.pk for t in tickets]).update(state=Ticket.State.MERGED)

        assert "repair_halt_recovered" not in _decisions(question)
        _assert_drained_by(question, "subject_terminal")


class TestARecoveryThatDoesNotCountKeepsTheRow:
    def test_a_lane_with_no_success_is_kept(self) -> None:
        _, question = _halted(9_020)

        _assert_kept(question)

    @pytest.mark.parametrize("failure", ["refusal", "crash"])
    def test_a_failure_after_the_success_is_kept(self, failure: str) -> None:
        ticket, question = _halted(9_021)
        _attempt(_task(ticket), "success", hours_ago=3)
        _attempt(_task(ticket, status=Task.Status.FAILED), failure, hours_ago=2)

        _assert_kept(question)

    def test_a_success_in_another_phase_is_kept(self) -> None:
        ticket, question = _halted(9_022, "coding")
        _attempt(_task(ticket, "testing"), "success", hours_ago=3)

        _assert_kept(question)

    def test_a_failure_in_another_phase_does_not_block_the_recovery(self) -> None:
        ticket, question = _halted(9_023, "coding")
        _attempt(_task(ticket), "success", hours_ago=3)
        _attempt(_task(ticket, "testing", status=Task.Status.FAILED), "crash", hours_ago=2)

        _assert_drained_by(question, "repair_halt_recovered")

    def test_a_success_from_a_task_still_parked_on_a_pending_question_is_kept(self) -> None:
        ticket, question = _halted(9_024)
        parked = _task(ticket)
        _attempt(parked, "success", hours_ago=3)
        DeferredQuestion.record("needs input", parked_task=parked)

        _assert_kept(question)

    def test_a_row_whose_parked_tasks_are_gone_is_kept_whatever_its_session_ticket_did(self) -> None:
        ticket, question = _halted(9_025)
        _attempt(_task(ticket), "success", hours_ago=3)
        Task.objects.filter(execution_reason__contains=HALT_STAMP).delete()

        assert "repair_halt_recovered" not in _decisions(question)
        drain_pending_questions()
        question.refresh_from_db()
        assert question.is_pending


class TestASuccessThatDidNotPassThePhaseKeepsTheRow:
    @pytest.mark.parametrize("resolution", [{"answer": "use main"}, {"dismissed_reason": "no longer needed"}])
    def test_an_owner_stop_whose_question_was_resolved_is_kept(self, resolution: dict[str, str]) -> None:
        ticket, question = _halted(9_040)
        _, asked = _owner_stop(ticket)
        assert DeferredQuestion.consume(asked.pk, **resolution) is not None

        _assert_kept(question)

    def test_a_no_op_over_a_completed_row_is_kept_even_once_its_task_has_completed(self) -> None:
        ticket, question = _halted(9_042)
        task = _task(ticket)
        interrupted = record_noop_over_completed_row(task, interruption="lease lapsed")
        _restamp(interrupted, hours_ago=3)
        Task.objects.filter(pk=task.pk).update(status=Task.Status.COMPLETED)

        assert interrupted.outcome == TaskAttempt.Outcome.SUCCESS
        _assert_kept(question)

    @pytest.mark.parametrize("status", [Task.Status.PENDING, Task.Status.CLAIMED])
    def test_a_success_on_a_task_that_never_completed_is_kept(self, status: str) -> None:
        ticket, question = _halted(9_043)
        _attempt(_task(ticket, status=status), "success", hours_ago=3)

        _assert_kept(question)

    def test_another_ticket_that_only_asked_the_owner_leaves_the_row_pending(self) -> None:
        recovered = _ticket(9_044)
        asked_only = _ticket(9_045)
        _failed_lane(recovered)
        _failed_lane(asked_only)
        question = _escalate()
        _attempt(_task(recovered), "success", hours_ago=3)
        _, asked = _owner_stop(asked_only)
        DeferredQuestion.consume(asked.pk, answer="use main")

        _assert_kept(question)


class TestAStuckRedispatchHaltStillDrainsBesideARecoveredRepairHalt:
    def test_it_drains_in_the_same_sweep_as_a_recovered_repair_halt(self) -> None:
        recovered, repair_halt = _halted(9_032)
        _attempt(_task(recovered), "success", hours_ago=3)
        stuck_halt = _stuck_redispatch_halt(9_033, success_hours_ago=-1)
        older_success_halt = _stuck_redispatch_halt(9_034, success_hours_ago=3)

        assert _decisions(older_success_halt) == KEPT_BY_STATE_ONLY
        assert drain_pending_questions().drained == 2
        assert _drain_resolver(repair_halt) == "repair_halt_recovered"
        assert _drain_resolver(stuck_halt) == "halt_trigger_cleared"
        older_success_halt.refresh_from_db()
        assert older_success_halt.is_pending


class TestAStuckRedispatchHaltClearsOnlyOnItsOwnPhase:
    def test_a_later_success_in_the_halted_phase_drains_it(self) -> None:
        question = _stuck_redispatch_halt(9_050, success_hours_ago=-1)

        _assert_drained_by(question, "halt_trigger_cleared")

    def test_a_later_success_in_another_phase_keeps_it(self) -> None:
        question = _stuck_redispatch_halt(9_051, success_hours_ago=-1, success_phase="testing")

        assert "halt_trigger_cleared" not in _decisions(question)
        drain_pending_questions()
        question.refresh_from_db()
        assert question.is_pending

    def test_a_newer_failure_in_the_halted_phase_keeps_it(self) -> None:
        question = _stuck_redispatch_halt(9_052, success_hours_ago=-1)
        ticket = Ticket.objects.get(pk=9_052)
        _attempt(_task(ticket, status=Task.Status.FAILED), "crash", hours_ago=-2)

        assert "halt_trigger_cleared" not in _decisions(question)

    def test_a_halt_with_no_failure_before_it_names_no_phase_and_is_kept(self) -> None:
        ticket = _ticket(9_053)
        question = DeferredQuestion.record("halted", dedupe_marker=f"stuck-redispatch-halt:{ticket.pk}")
        _attempt(_task(ticket), "success", hours_ago=-1)

        assert "halt_trigger_cleared" not in _decisions(question)
