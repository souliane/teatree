import json
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path

import pytest
from django.db import connection, connections, transaction
from django.utils import timezone
from django_tasks_db.models import DBTaskResult

from teatree.core.agent_admission import agent_admission_verdict, headless_admission_status
from teatree.core.managers_admission import LoopPlace
from teatree.core.modelkit.advisory_lock import advisory_transaction_lock
from teatree.core.modelkit.loop_run_registry import LOOP_RUN_DUTIES, LOOP_RUN_KINDS
from teatree.core.modelkit.phases import PERIODIC_LOOP_PHASES
from teatree.core.models import Session, Task, Ticket
from teatree.core.task_dispatch import admit_waiting_tasks
from teatree.loop.scanners.backlog_sweep import BacklogSweepScanner
from teatree.loops import agent_queues
from teatree.task_queues import CHEAP_TASK_QUEUE, DEFAULT_TASK_QUEUE, LOOP_LANE_TASK_QUEUE, PERIODIC_TASK_QUEUE
from tests.teatree_seam_default.test_headless_admission_runtime import measured_host as measured_host_fixture
from tests.teatree_seam_default.test_headless_admission_runtime import seed, tasks

pytestmark = [pytest.mark.django_db, pytest.mark.real_measured_admission]

measured_host = measured_host_fixture


def _book_task(task_pk: int) -> bool:
    try:
        return LoopPlace.book(Task.objects.all(), task_pk)
    finally:
        connections.close_all()


def _wait_for_competing_booking() -> None:
    deadline = time.monotonic() + 5
    with connection.cursor() as cursor:
        while time.monotonic() < deadline:
            cursor.execute(
                "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE locktype = 'advisory' AND NOT granted"
                " AND pg_backend_pid() = ANY(pg_blocking_pids(pid)))"
            )
            if cursor.fetchone() == (True,):
                return
            time.sleep(0.01)
    pytest.fail("the competing booking never waited for the loop place lock")


@pytest.mark.django_db(transaction=True)
class TestCompetingBookings:
    @pytest.mark.parametrize("peril", [False, True], ids=["already-booked", "peril-during-booking"])
    def test_a_waiting_booking_observes_what_changed_while_it_waited(self, measured_host: Path, *, peril: bool) -> None:
        first, second = waiting("backlog_sweep"), waiting("backlog_sweep")
        with ThreadPoolExecutor(max_workers=1) as executor:
            with transaction.atomic():
                advisory_transaction_lock("loop-run-admission:backlog_sweep")
                waiting_booking = executor.submit(_book_task, second.pk)
                _wait_for_competing_booking()
                if peril:
                    now = timezone.now().timestamp()
                    (measured_host / "admission-measurements.json").write_text(
                        json.dumps({"decided_at": now, "peril_at": now, "count": 4, "reason": "peril: memory"})
                    )
                else:
                    assert LoopPlace.book(Task.objects.all(), first.pk)
            assert waiting_booking.result(timeout=5) is False
        second.refresh_from_db()
        assert second.admitted_at is None


def full_shared_bound(root: Path) -> list[Task]:
    seed(root, count=4, changed_at=timezone.now().timestamp())
    return tasks(4)


def hold_on_cpu(root: Path) -> None:
    (root / "proc/stat").write_text("cpu  990 0 0 10 0 0 0 0 0 0\n" + "".join(f"cpu{i} 1\n" for i in range(16)))


def waiting(phase: str, *, hours: int = 0, role: str | None = None) -> Task:
    ticket = Ticket.objects.create(
        overlay="t3-teatree", role=role or (Ticket.Role.REVIEWER if phase == "reviewing" else Ticket.Role.AUTHOR)
    )
    row = Task(ticket=ticket, session=Session.objects.create(ticket=ticket), phase=phase)
    Task.objects.bulk_create([row])
    Task.objects.filter(pk=row.pk).update(created_at=timezone.now() - timedelta(hours=hours))
    return row


def queue_of(row: Task) -> str:
    return DBTaskResult.objects.get(args_kwargs__args__0=row.pk).queue_name


def every_loop_created_task() -> list[Task]:
    return [
        *(waiting(duty.phases[0]) for duty in LOOP_RUN_DUTIES.values() if duty.phases),
        *(waiting("reviewing") for _ in range(9)),
    ]


class TestLoopLane:
    def test_grouping_and_triage_share_the_backlog_loops_place(self, measured_host: Path) -> None:
        full_shared_bound(measured_host)
        grouping, triage = waiting("backlog_sweep"), waiting("triage_assessing")

        assert len(admit_waiting_tasks(at="backlog duties due")) == 1
        assert Task.objects.filter(pk__in=(grouping.pk, triage.pk), admitted_at__isnull=False).count() == 1

    def test_only_the_second_run_of_the_same_kind_waits_at_booking(self, measured_host: Path) -> None:
        full_shared_bound(measured_host)
        first, second = waiting("backlog_sweep"), waiting("backlog_sweep")
        docs = waiting("docs_refresh")

        assert set(admit_waiting_tasks(at="two sweeps due")) == {first.pk, docs.pk}

        Task.objects.filter(pk=first.pk).update(status=Task.Status.COMPLETED)
        assert admit_waiting_tasks(at="first sweep ended") == [second.pk]

    def test_health_reports_the_periodic_pool_separately_from_reviews(self, measured_host: Path) -> None:
        full_shared_bound(measured_host)
        waiting("backlog_sweep")
        waiting("reviewing")
        admit_waiting_tasks(at="health")

        status = headless_admission_status().as_json()
        assert status["occupied"] == 4
        assert status["loop_occupied"] == 1
        assert status["loop_places"] == len(LOOP_RUN_KINDS)

    def test_every_loop_created_task_is_seated_at_once_on_the_loop_lane_queue_while_the_shared_bound_is_full(
        self,
        measured_host: Path,
    ) -> None:
        full_shared_bound(measured_host)
        loop_rows = every_loop_created_task()
        ordinary = [waiting("coding"), waiting("planning"), waiting("reviewing", role=Ticket.Role.AUTHOR)]

        assert set(admit_waiting_tasks(at="loop lane")) == {row.pk for row in loop_rows}

        assert all(
            queue_of(row) == (PERIODIC_TASK_QUEUE if row.phase in PERIODIC_LOOP_PHASES else LOOP_LANE_TASK_QUEUE)
            for row in loop_rows
        )
        assert all(Task.objects.get(pk=row.pk).admitted_at is None for row in ordinary)
        occupied = headless_admission_status().occupied
        assert (occupied.shared, occupied.loop) == (4, len(loop_rows))

    def test_the_worker_keeps_one_loop_lane_executor_for_each_seated_loop_task(self, measured_host: Path) -> None:
        full_shared_bound(measured_host)
        loop_rows = every_loop_created_task()
        admit_waiting_tasks(at="loop lane")

        queues = agent_queues.read_agent_queues()

        periodic = sum(bool(duty.phases) for duty in LOOP_RUN_DUTIES.values())
        assert queues.count(PERIODIC_TASK_QUEUE) == periodic
        assert queues.count(LOOP_LANE_TASK_QUEUE) == len(loop_rows) - periodic

    def test_every_other_task_still_waits_for_a_shared_seat_on_the_shared_executors(self, measured_host: Path) -> None:
        running = full_shared_bound(measured_host)
        coding = waiting("coding")
        own_review = waiting("reviewing", role=Ticket.Role.AUTHOR)

        assert admit_waiting_tasks(at="full") == []
        assert agent_admission_verdict().denied_reason("coding", task_pk=coding.pk) is not None

        Task.objects.filter(pk__in=[row.pk for row in running]).update(status=Task.Status.COMPLETED)
        seated = admit_waiting_tasks(at="seats free")

        assert seated
        assert set(seated) <= {coding.pk, own_review.pk}
        assert {queue_of(Task.objects.get(pk=pk)) for pk in seated} <= {DEFAULT_TASK_QUEUE, CHEAP_TASK_QUEUE}

    def test_a_cpu_hold_narrows_nothing_in_the_lane(self, measured_host: Path) -> None:
        full_shared_bound(measured_host)
        hold_on_cpu(measured_host)
        reviews = [waiting("reviewing") for _ in range(7)]

        assert admit_waiting_tasks(at="CPU hold") == [row.pk for row in reviews]

    def test_periodic_work_waiting_past_a_day_is_superseded_and_its_next_scan_queues_a_fresh_run(
        self,
        measured_host: Path,
    ) -> None:
        full_shared_bound(measured_host)
        stale = waiting("backlog_sweep", hours=25)
        Ticket.objects.filter(pk=stale.ticket_id).update(issue_url="backlog-sweep://t3-teatree")
        fresh = waiting("docs_refresh", hours=23)
        review = waiting("reviewing", hours=72)
        coding = waiting("coding", hours=72)

        assert set(admit_waiting_tasks(at="freshness")) == {fresh.pk, review.pk}

        stale.refresh_from_db()
        assert stale.status == Task.Status.FAILED
        assert stale.failure_kind == "superseded"
        assert "waited 25 h unseated, past its 24 h freshness window" in stale.failure_reason
        coding.refresh_from_db()
        assert coding.status == Task.Status.PENDING
        assert [signal.kind for signal in BacklogSweepScanner(overlay_name="t3-teatree").scan()] == [
            "backlog_sweep.queued"
        ]
        assert Task.objects.filter(ticket_id=stale.ticket_id, status=Task.Status.PENDING).exists()
