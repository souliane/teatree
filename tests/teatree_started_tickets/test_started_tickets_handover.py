"""A recovery task continues the step before it: its session when it can, its plan and last result in its brief."""

import datetime as dt
import uuid
from collections.abc import Iterator
from contextlib import contextmanager

import pytest
from django.db import transaction
from django.db.models.signals import post_save
from django.utils import timezone

from teatree.agents.prompt import build_system_context, build_task_prompt
from teatree.agents.session_lineage import resume_session_id
from teatree.core.models import IssuedSession, Session, Task, TaskAttempt, Ticket
from teatree.core.models.plan_artifact import PlanArtifact
from teatree.started_tickets import handover, recovery
from teatree.started_tickets.sweep import sweep
from teatree.started_tickets.verdict import Kind, Verdict
from tests.teatree_started_tickets.test_started_tickets import _DEFECT, _failed, _pending, _started
from tests.teatree_started_tickets.test_started_tickets_interrupted import CRASHED
from tests.teatree_started_tickets.test_started_tickets_investigation import _investigation

_PLAN = "PLAN-MARK: split the migration, then backfill."
_BASE = "d" * 40
_LAST_RESULT = "RESULT-MARK: three tests fail in the backfill."


def _halted(
    ticket: Ticket, phase: str, *, error: str = CRASHED, session_id: str = "", result: dict | None = None, **fields: int
) -> Task:
    session = Session.objects.create(ticket=ticket, agent_id=phase)
    task = Task.objects.create(ticket=ticket, session=session, phase=phase, status=Task.Status.FAILED)
    if session_id:
        IssuedSession.objects.update_or_create(session_id=session_id, defaults={"task": task})
    TaskAttempt.objects.create(
        task=task,
        ended_at=timezone.now(),
        exit_code=1,
        error=error,
        agent_session_id=session_id,
        result=result or {},
        selected_harness="claude_sdk",
        **fields,
    )
    return task


def _two_halted(ticket: Ticket, phase: str, **kwargs: object) -> Task:
    _halted(ticket, phase, **kwargs)
    return _halted(ticket, phase, **kwargs)


def _halt_at_the_budget(ticket: Ticket, phase: str, **kwargs: object) -> None:
    Ticket.objects.filter(pk=ticket.pk).update(state=Ticket.State.CODED)
    _two_halted(ticket, phase, **kwargs)
    sweep()


def _plan(ticket: Ticket) -> None:
    PlanArtifact.objects.filter(ticket=ticket).update(plan_text=_PLAN, base_sha=_BASE)


@contextmanager
def _first_committed_state_of_a_new_task() -> Iterator[list[tuple[int | None, str]]]:
    """What a worker polling for work could read of a task the moment it first becomes visible to it."""
    seen: list[tuple[int | None, str]] = []

    def watch(sender: type[Task], instance: Task, *, created: bool, **_: object) -> None:
        if created:
            transaction.on_commit(
                lambda: seen.append(Task.objects.values_list("parent_task_id", "execution_reason").get(pk=instance.pk))
            )

    post_save.connect(watch, sender=Task)
    try:
        yield seen
    finally:
        post_save.disconnect(watch, sender=Task)


class TestStartedTicketsHandover:
    @pytest.mark.django_db
    def test_a_re_run_after_a_halt_resumes_the_session_that_halted(self) -> None:
        ticket = _started(7601, state=Ticket.State.SELF_REVIEWED)
        session_id = str(uuid.uuid4())
        halted = _two_halted(ticket, "shipping", session_id=session_id)

        sweep()

        [rerun] = _pending(ticket)
        assert (rerun.phase, rerun.parent_task, rerun.session_continuation) == (
            "shipping",
            halted,
            Task.SessionContinuation.PARENT,
        )
        assert resume_session_id(rerun) == session_id

    @pytest.mark.django_db
    def test_a_re_run_starts_fresh_when_the_halted_conversation_is_too_large_to_continue(self) -> None:
        ticket = _started(7602, state=Ticket.State.SELF_REVIEWED)
        halted = _two_halted(
            ticket, "shipping", session_id=str(uuid.uuid4()), context_tokens=1_000_000, context_window_tokens=1_000_000
        )

        sweep()

        [rerun] = _pending(ticket)
        assert (rerun.parent_task, rerun.session_continuation) == (halted, Task.SessionContinuation.FRESH)
        assert resume_session_id(rerun) == ""

    @pytest.mark.django_db
    def test_a_re_run_starts_fresh_when_the_halted_step_never_held_a_session(self) -> None:
        ticket = _started(7603, state=Ticket.State.SELF_REVIEWED)
        _two_halted(ticket, "shipping")

        sweep()

        [rerun] = _pending(ticket)
        assert (rerun.session_continuation, resume_session_id(rerun)) == (Task.SessionContinuation.FRESH, "")

    @pytest.mark.django_db
    def test_a_debugging_task_carries_the_plan_and_its_base_but_continues_no_session_of_another_phase(self) -> None:
        ticket = _started(7604, state=Ticket.State.CODED)
        _plan(ticket)

        _halt_at_the_budget(ticket, "testing", session_id=str(uuid.uuid4()), error=_DEFECT)

        debugging = _investigation(ticket)
        prompt = build_task_prompt(debugging)
        assert (_PLAN in prompt, _BASE in prompt) == (True, True)
        assert (debugging.parent_task.phase, debugging.session_continuation) == (
            "testing",
            Task.SessionContinuation.FRESH,
        )
        assert resume_session_id(debugging) == ""

    @pytest.mark.django_db
    def test_the_halted_step_s_last_result_reaches_the_task_that_investigates_it_once(self) -> None:
        ticket = _started(7605, state=Ticket.State.CODED)
        _plan(ticket)

        _halt_at_the_budget(ticket, "testing", error=_DEFECT, result={"summary": _LAST_RESULT})

        debugging = _investigation(ticket)
        assert _LAST_RESULT not in build_task_prompt(debugging)
        assert build_system_context(debugging, skills=[]).count(_LAST_RESULT) == 1

    @pytest.mark.django_db
    def test_an_operational_retry_resumes_the_session_of_the_step_that_failed_and_keeps_its_title(self) -> None:
        ticket = _started(7607, state=Ticket.State.CODED)
        session_id = str(uuid.uuid4())
        failed = _halted(ticket, "testing", session_id=session_id)
        past = (timezone.now() - dt.timedelta(hours=1)).isoformat()
        ticket.merge_extra(set_keys={recovery.RECOVERY_KEY: {"push": {"retries": 0, "debugging": 0, "after": past}}})
        halt = Verdict(ticket, Kind.HALTED, "push refused", "testing", anchor_pk=failed.attempts.get().pk)

        recovery.recover(halt, "push", "push refused: no route to the remote")

        [retry] = _pending(ticket)
        assert retry.execution_reason.startswith("Retry operational failure.")
        assert (retry.parent_task, retry.session_continuation) == (failed, Task.SessionContinuation.PARENT)
        assert resume_session_id(retry) == session_id

    @pytest.mark.django_db
    def test_a_reviewer_ticket_gets_no_parent_and_no_plan_from_the_hand_over(self) -> None:
        ticket = _started(7608, state=Ticket.State.SELF_REVIEWED)
        Ticket.objects.filter(pk=ticket.pk).update(role=Ticket.Role.REVIEWER)
        ticket.refresh_from_db()
        _halted(ticket, "reviewing", session_id=str(uuid.uuid4()))
        session = Session.objects.create(ticket=ticket, agent_id="reviewing")

        minted = handover.carry(ticket, lambda: Task.objects.create(ticket=ticket, session=session, phase="reviewing"))

        minted.refresh_from_db()
        assert (minted.parent_task_id, minted.session_continuation, minted.execution_reason) == (
            None,
            Task.SessionContinuation.FRESH,
            "",
        )

    @pytest.mark.django_db
    def test_a_task_that_was_already_in_flight_keeps_its_own_parent_and_session(self) -> None:
        ticket = _started(7609, state=Ticket.State.SELF_REVIEWED)
        _halted(ticket, "shipping", session_id=str(uuid.uuid4()))
        waiting = ticket.schedule_shipping()

        handover.carry(ticket, lambda: waiting)

        waiting.refresh_from_db()
        assert (waiting.parent_task_id, waiting.session_continuation) == (None, Task.SessionContinuation.FRESH)

    @pytest.mark.django_db
    def test_a_review_task_gets_no_second_copy_of_the_plan_its_own_brief_carries(self) -> None:
        ticket = _started(7610, state=Ticket.State.CODED)
        _plan(ticket)
        session = Session.objects.create(ticket=ticket, agent_id="reviewing")

        minted = handover.carry(ticket, lambda: Task.objects.create(ticket=ticket, session=session, phase="reviewing"))

        assert _PLAN not in minted.execution_reason

    @pytest.mark.django_db
    def test_a_ticket_with_no_recorded_plan_gets_no_plan_block(self) -> None:
        ticket = _started(7611, state=Ticket.State.WORK_STARTED)
        session = Session.objects.create(ticket=ticket, agent_id="planning")

        minted = handover.carry(ticket, lambda: Task.objects.create(ticket=ticket, session=session, phase="planning"))

        assert "Recorded plan" not in minted.execution_reason

    @pytest.mark.django_db
    def test_a_review_re_run_on_an_author_ticket_stays_cold_and_independent_of_the_review_before_it(self) -> None:
        ticket = _started(7612, state=Ticket.State.TESTED)
        _plan(ticket)
        halted = _two_halted(ticket, "reviewing", session_id=str(uuid.uuid4()))

        minted = handover.carry(ticket, ticket.schedule_review)

        assert minted.phase == "reviewing"
        assert (minted.parent_task_id, minted.session_continuation, _PLAN in minted.execution_reason) == (
            None,
            Task.SessionContinuation.FRESH,
            False,
        )
        assert resume_session_id(minted) == ""
        assert halted.child_tasks.count() == 0

    @pytest.mark.django_db
    @pytest.mark.parametrize("phase", ["planning", "shipping"])
    def test_a_planning_or_shipping_phase_gets_no_parent_after_another_phase(self, phase: str) -> None:
        ticket = _started(7613, state=Ticket.State.CODED)
        _plan(ticket)
        _halted(ticket, "testing", error=_DEFECT, result={"summary": _LAST_RESULT})
        session = Session.objects.create(ticket=ticket, agent_id=phase)

        minted = handover.carry(ticket, lambda: Task.objects.create(ticket=ticket, session=session, phase=phase))

        assert (minted.parent_task_id, minted.session_continuation) == (None, Task.SessionContinuation.FRESH)
        assert (_PLAN in minted.execution_reason) is (phase == "planning")

    @pytest.mark.django_db(transaction=True)
    def test_an_idle_recovery_task_is_never_visible_to_a_worker_before_its_parent_and_plan_are_on_it(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr("teatree.core.managers_task_claim.claim_admission_block_reason", lambda: "")
        ticket = _started(7614, state=Ticket.State.CODED)
        _plan(ticket)
        failed = _failed(ticket, "testing", hours_ago=0)

        with _first_committed_state_of_a_new_task() as seen:
            [outcome] = [o for o in sweep() if o.ticket == ticket.pk]

        [(parent_pk, reason)] = seen
        assert outcome.action.startswith("scheduled testing task")
        assert (parent_pk, _PLAN in reason) == (failed.pk, True)
