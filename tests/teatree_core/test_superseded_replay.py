from datetime import timedelta

import pytest
from django.utils import timezone

from teatree.core.models import PlanArtifact, Session, Task, Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.task_phase_disposition import record_stuck_transition_question
from teatree.core.question_heal import withdraw_healed
from teatree.loop import transient_requeue, transient_requeue_disposal
from teatree.loop.transient_requeue import _non_terminal_failed_tasks


def _ticket(number: int, state: str) -> Ticket:
    ticket = Ticket.objects.create(
        role=Ticket.Role.AUTHOR,
        state=state,
        overlay="t3-teatree",
        issue_url=f"https://gitlab.com/example-group/tooling/example-factory/-/work_items/{number}",
    )
    PlanArtifact.record_bypass(ticket=ticket, plan_text="plan", recorded_by="tests")
    return ticket


def _wedge_row_for(ticket: Ticket, task: Task, phase: str, *, refusal: str) -> DeferredQuestion:
    record_stuck_transition_question(task, phase=phase, ticket=ticket, refusal=refusal)
    return DeferredQuestion.objects.get(dedupe_marker__startswith=f"fsm-wedge:{ticket.pk}:{phase}:")


def _wedge_over_a_task_that_predates_it(
    ticket: Ticket, carrying_status: str, *, phase: str = "planning"
) -> DeferredQuestion:
    Task.objects.create(
        ticket=ticket,
        session=Session.objects.create(ticket=ticket, agent_id="coding"),
        phase="coding",
        status=carrying_status,
    )
    wedged = Task.objects.create(
        ticket=ticket,
        session=Session.objects.create(ticket=ticket, agent_id=phase),
        phase=phase,
        status=Task.Status.COMPLETED,
    )
    return _wedge_row_for(ticket, wedged, phase, refusal="its plan has no task")


def _stamps_core_writes_on_a_task() -> list[str]:
    return sorted(
        {
            value
            for module in (transient_requeue, transient_requeue_disposal)
            for name, value in vars(module).items()
            if name.endswith("_STAMP") and isinstance(value, str)
        }
    )


def _failed_task(ticket: Ticket, session: Session, flavor: str) -> None:
    held = flavor == "retained-claim"
    Task.objects.create(
        ticket=ticket,
        session=session,
        phase="coding",
        status=Task.Status.FAILED,
        execution_reason=f"result_schema_invalid\n{flavor}".strip() if flavor and not held else "result_schema_invalid",
        claimed_by="another-holder" if held else "",
        lease_expires_at=timezone.now() + timedelta(minutes=5) if held else None,
    )


class TestSupersededReplay:
    @pytest.mark.django_db
    @pytest.mark.parametrize(
        ("state", "carrying_status", "phase", "heals"),
        [
            (Ticket.State.PLAN_RECORDED, Task.Status.PENDING, "planning", True),
            (Ticket.State.PLAN_RECORDED, Task.Status.CLAIMED, "planning", True),
            (Ticket.State.PLAN_RECORDED, Task.Status.FAILED, "planning", False),
            (Ticket.State.WORK_STARTED, Task.Status.PENDING, "planning", False),
            (Ticket.State.TESTED, Task.Status.PENDING, "testing", False),
        ],
        ids=["pending-carrier", "claimed-carrier", "failed-carrier", "ticket-behind-plan-recorded", "testing-row"],
    )
    def test_a_planning_wedge_row_heals_only_while_an_older_active_task_carries_a_recorded_plan(
        self, state: str, carrying_status: str, phase: str, *, heals: bool
    ) -> None:
        ticket = _ticket(413, state)
        row = _wedge_over_a_task_that_predates_it(ticket, carrying_status, phase=phase)

        pending = withdraw_healed([row])

        row.refresh_from_db()
        if heals:
            assert (pending, row.resolved_via, row.dismissed_reason) == (
                [],
                DeferredQuestion.ResolvedVia.STALE,
                f"ticket {ticket.pk} carries its plan's work in an active task",
            )
        else:
            assert (pending, row.dismissed_at) == ([row], None)

    @pytest.mark.django_db
    def test_a_wedge_row_stays_pending_when_only_another_ticket_has_an_active_task(self) -> None:
        bystander = _ticket(414, Ticket.State.PLAN_RECORDED)
        Task.objects.create(
            ticket=bystander,
            session=Session.objects.create(ticket=bystander, agent_id="coding"),
            phase="coding",
            status=Task.Status.PENDING,
        )
        ticket = _ticket(413, Ticket.State.PLAN_RECORDED)
        row = _wedge_over_a_task_that_predates_it(ticket, Task.Status.FAILED)

        pending = withdraw_healed([row])

        assert pending == [row]

    @pytest.mark.django_db
    @pytest.mark.parametrize("flavor", ["", "retained-claim", *_stamps_core_writes_on_a_task()])
    def test_the_replay_holds_back_exactly_when_the_requeue_sweep_scans_the_failed_task(self, flavor: str) -> None:
        ticket = _ticket(413, Ticket.State.PLAN_RECORDED)
        session = Session.objects.create(ticket=ticket, agent_id="coding")
        _failed_task(ticket, session, flavor)
        Task.objects.create(ticket=ticket, session=session, phase="planning", status=Task.Status.COMPLETED)

        scanned_by_the_sweep = {task.pk for task in _non_terminal_failed_tasks() if task.ticket_id == ticket.pk}
        Task.objects.replay_orphaned_transitions()

        queued = ticket.tasks.filter(status=Task.Status.PENDING).exists()
        assert queued is not bool(scanned_by_the_sweep)

    @pytest.mark.django_db
    def test_a_settled_ticket_has_nothing_for_the_sweep_to_scan(self) -> None:
        ticket = _ticket(413, Ticket.State.PR_OPENED)
        _failed_task(ticket, Session.objects.create(ticket=ticket, agent_id="coding"), "")

        assert ticket.is_settled
        assert not {task.pk for task in _non_terminal_failed_tasks() if task.ticket_id == ticket.pk}
