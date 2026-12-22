from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest

from teatree.core.modelkit.task_failure_taxonomy import HALT_STAMP
from teatree.core.models import DeferredQuestion, Session, Task, Ticket, Worktree
from teatree.core.models.plan_artifact import PlanArtifact
from teatree.core.models.types import AdequacySection, PlanAdequacy
from teatree.loop.transient_requeue_disposal import LIVE_SUCCESSOR_STAMP, SUPERSEDED_HEAD_STAMP

_PLAN_CURRENCY_GATE = "teatree.core.gates.plan_currency_gate"
_SEAM = "the replay queues planned work only while no task is in flight"


def _planned_ticket(*, seam: str = "", number: int = 535) -> Ticket:
    ticket = Ticket.objects.create(
        overlay="t3-teatree",
        role=Ticket.Role.AUTHOR,
        state=Ticket.State.PLAN_RECORDED,
        issue_url=f"https://gitlab.com/example-group/tooling/example-factory/-/work_items/{number}",
    )
    PlanArtifact.record(
        ticket=ticket,
        plan_text="A plan for the replay fixture",
        recorded_by="tests",
        base_sha="a" * 40,
        adequacy=PlanAdequacy(
            design=AdequacySection(content="The replay fixture"),
            integration_seams=AdequacySection(content=[seam])
            if seam
            else AdequacySection(none_reason="No integration seam"),
            edge_cases=AdequacySection(none_reason="No edge case"),
            test_strategy=AdequacySection(content="Count the queued tasks"),
            acceptance_criteria=AdequacySection(none_reason="No acceptance criteria"),
        ),
    )
    return ticket


def _reason_stamped_with(stamp: str) -> str:
    return f"result_schema_invalid\n{stamp}" if stamp else "result_schema_invalid"


def _replanned_over_a_failed_coding_task(*, parked_by: str = "", seam: str = "") -> tuple[Ticket, Task]:
    ticket = _planned_ticket(seam=seam)
    session = Session.objects.create(ticket=ticket, agent_id="coding")
    Task.objects.create(
        ticket=ticket,
        session=session,
        phase="coding",
        status=Task.Status.FAILED,
        execution_reason=_reason_stamped_with(parked_by),
    )
    planning = Task.objects.create(ticket=ticket, session=session, phase="planning", status=Task.Status.COMPLETED)
    return ticket, planning


def _wedge_markers() -> list[str]:
    return sorted(
        DeferredQuestion.objects.filter(dedupe_marker__startswith="fsm-wedge:").values_list("dedupe_marker", flat=True)
    )


@contextmanager
def _gate_sees_the_plan_base_moved(ticket: Ticket, checkout: Path) -> Generator[None]:
    Worktree.objects.create(
        overlay="t3-teatree",
        ticket=ticket,
        repo_path="example-factory",
        branch="413-fix",
        extra={"worktree_path": str(checkout)},
    )
    with (
        patch(f"{_PLAN_CURRENCY_GATE}.fetch_target_head", return_value="b" * 40),
        patch(f"{_PLAN_CURRENCY_GATE}.commits_between_touching_paths", return_value=("c" * 40,)),
    ):
        yield


class TestWriteLockHolders:
    @pytest.mark.django_db
    @pytest.mark.parametrize("status", sorted(Task.Status.active()))
    @pytest.mark.parametrize("phase", ["coding", "debugging"])
    def test_the_replay_does_not_requeue_planned_work_while_a_task_is_in_flight(self, status: str, phase: str) -> None:
        ticket = _planned_ticket()
        session = Session.objects.create(ticket=ticket, agent_id="coding")
        active = Task.objects.create(ticket=ticket, session=session, phase=phase, status=status)
        planning = Task.objects.create(ticket=ticket, session=session, phase="planning", status=Task.Status.COMPLETED)

        Task.objects.replay_orphaned_transitions()

        assert list(ticket.tasks.order_by("pk").values_list("pk", "phase", "status")) == [
            (active.pk, phase, status),
            (planning.pk, "planning", Task.Status.COMPLETED),
        ]

    @pytest.mark.django_db
    def test_the_replay_queues_planned_work_when_no_task_is_in_flight(self) -> None:
        ticket = _planned_ticket()
        session = Session.objects.create(ticket=ticket, agent_id="planning")
        Task.objects.create(ticket=ticket, session=session, phase="planning", status=Task.Status.COMPLETED)

        Task.objects.replay_orphaned_transitions()

        assert list(ticket.tasks.filter(status__in=Task.Status.active()).values_list("phase", flat=True)) == ["coding"]

    @pytest.mark.django_db
    def test_a_failed_task_of_another_ticket_does_not_hold_back_the_replay(self) -> None:
        _replanned_over_a_failed_coding_task()
        ticket = _planned_ticket(number=536)
        session = Session.objects.create(ticket=ticket, agent_id="planning")
        Task.objects.create(ticket=ticket, session=session, phase="planning", status=Task.Status.COMPLETED)

        Task.objects.replay_orphaned_transitions()

        assert list(ticket.tasks.filter(status__in=Task.Status.active()).values_list("phase", flat=True)) == ["coding"]

    @pytest.mark.django_db
    @pytest.mark.parametrize(
        ("parked_by", "queued_phases"),
        [("", []), (HALT_STAMP, ["coding"]), (LIVE_SUCCESSOR_STAMP, ["coding"]), (SUPERSEDED_HEAD_STAMP, ["coding"])],
        ids=["unstamped-awaits-the-requeue-sweep", "halt-stamped", "superseded-parked", "head-superseded-parked"],
    )
    def test_the_replay_queues_planned_work_unless_a_failed_task_awaits_the_requeue_sweep(
        self, parked_by: str, queued_phases: list[str]
    ) -> None:
        ticket, _ = _replanned_over_a_failed_coding_task(parked_by=parked_by)

        Task.objects.replay_orphaned_transitions()

        assert list(ticket.tasks.order_by("pk").values_list("phase", "status")) == [
            ("coding", Task.Status.FAILED),
            ("planning", Task.Status.COMPLETED),
            *((phase, Task.Status.PENDING) for phase in queued_phases),
        ]
        assert _wedge_markers() == []

    @pytest.mark.django_db
    @pytest.mark.parametrize(
        ("parked_by", "wedge_rows"),
        [("", 0), (HALT_STAMP, 1)],
        ids=["awaits-the-requeue-sweep-records-no-wedge", "halted-records-the-wedge"],
    )
    def test_a_stale_plan_records_a_wedge_only_once_no_task_will_carry_it(
        self, tmp_path: Path, parked_by: str, wedge_rows: int
    ) -> None:
        ticket, planning = _replanned_over_a_failed_coding_task(parked_by=parked_by, seam=_SEAM)

        with _gate_sees_the_plan_base_moved(ticket, tmp_path):
            Task.objects.replay_orphaned_transitions()

        assert _wedge_markers() == [f"fsm-wedge:{ticket.pk}:planning:{planning.pk}"] * wedge_rows
