"""One ranked admission walk serves both the post_save receiver and the queue drain.

Admission used to book the row being saved whenever its lane had room, so a freshly
created task overtook every older row already waiting in the same lane, and a freed seat
sat empty until the next five-minute drain. These drive the real receiver and the real
drain; only the governor's box and quota probes are pinned.
"""

import datetime as dt
import types
from unittest.mock import patch

from django.core.management import call_command
from django.db.models import QuerySet
from django.db.models.signals import post_save
from django.tasks import Task as DjangoTask
from django.tasks import TaskResultStatus
from django.tasks import signals as task_signals
from django.test import TestCase, override_settings
from django.utils import timezone
from django_tasks_db.models import DBTaskResult

from teatree.agents.usage_window import record_park
from teatree.core import agent_admission as gate_mod
from teatree.core import task_dispatch as task_dispatch_mod
from teatree.core.admission import measured_runtime
from teatree.core.admission.measured_admission import Decision, capacity_danger
from teatree.core.admission.runtime_hooks import hooks
from teatree.core.admission_governor import QuotaSignal
from teatree.core.agent_admission import headless_admission_status
from teatree.core.managers_admission import RunPlaces
from teatree.core.models import LoopState, ModeOverride, PullRequest, Session, Task, Ticket, Worktree
from teatree.core.models.ticket_review_admission import ORIGIN_KEY, OWN
from teatree.core.models.usage_window_state import ADMISSION_HELD_PREFIX, CHECKPOINT_PARKED_PREFIX
from teatree.core.signals import _auto_enqueue_task
from teatree.core.task_dispatch import admit_waiting_tasks, enqueue_execution
from teatree.core.tasks import (
    TaskRunResult,
    TeardownDispatch,
    drain_queue_body,
    execute_provision,
    execute_ship,
    execute_task,
)
from teatree.loops.registry import iter_loops
from teatree.task_queues import (
    CHEAP_TASK_QUEUE,
    DEFAULT_TASK_QUEUE,
    LOOP_LANE_TASK_QUEUE,
    PERIODIC_TASK_QUEUE,
    TEARDOWN_TASK_QUEUE,
    tasks_setting,
)
from teatree.utils import throttled_log
from tests._expedite_kit import due_today
from tests._machine_probe import measured_line, pinned_capacity_inputs
from tests.teatree_core.conftest import HEALTHY_QUOTA_SIGNAL

SHARED_QUEUES = (DEFAULT_TASK_QUEUE, CHEAP_TASK_QUEUE)
#: The governor ceiling the pinned 8-core healthy box derives.
_CODING_CEILING = 4
#: The measured shared count in this fixture.
_REVIEW_WIDTH = 4


def _phase_per_queued_loop() -> list[str]:
    return sorted(loop.periodic_phases[0] for loop in iter_loops() if loop.periodic_phases)


_LOOP_PHASES_BEYOND_THE_DECLARED = ("escalation_composing",)


class TestPeriodicPhasesUseTheLoopLaneExecutors(TestCase):
    def test_architectural_review_uses_the_loop_lane_executors(self) -> None:
        with patch.object(task_dispatch_mod, "execute_task") as job:
            enqueue_execution(42, "architectural_review")
        job.using.assert_called_once_with(queue_name=PERIODIC_TASK_QUEUE)
        job.using.return_value.enqueue.assert_called_once_with(42, "architectural_review")

    def test_periodic_maintenance_uses_the_loop_lane_executors(self) -> None:
        with patch.object(task_dispatch_mod, "execute_task") as job:
            enqueue_execution(42, "backlog_sweep")
        job.using.assert_called_once_with(queue_name=PERIODIC_TASK_QUEUE)
        job.using.return_value.enqueue.assert_called_once_with(42, "backlog_sweep")


class _AdmissionCase(TestCase):
    def setUp(self) -> None:
        for name, signal in (
            ("read_quota_signal", HEALTHY_QUOTA_SIGNAL),
            ("read_capacity", Decision(4, "headroom", 4, hold=False, inputs={})),
        ):
            probe = patch.object(gate_mod, name, return_value=signal)
            probe.start()
            self.addCleanup(probe.stop)
        runner = patch.object(task_dispatch_mod, "execute_task")
        runner.start()
        self.addCleanup(runner.stop)
        self.ticket = Ticket.objects.create()

    def _task(self, phase: str, *, status: str = Task.Status.PENDING, ticket: Ticket | None = None) -> Task:
        # Existing claimed seats include expedited work; these cases exercise
        # ranking/total occupancy. Dedicated reservation regressions seed ordinary claims.
        owner = ticket or (
            Ticket.objects.create(extra=due_today()) if status == Task.Status.CLAIMED else self._ticket_free_for(phase)
        )
        return Task.objects.create(
            ticket=owner,
            session=Session.objects.create(ticket=owner),
            status=status,
            phase=phase,
            lease_expires_at=timezone.now() + dt.timedelta(hours=1) if status == Task.Status.CLAIMED else None,
        )

    def _ticket_free_for(self, phase: str) -> Ticket:
        taken = self.ticket.tasks.filter(phase=phase, status__in=Task.Status.active()).exists()
        return Ticket.objects.create() if taken else self.ticket

    def _fill_the_review_lane(self) -> list[Task]:
        return [self._task("reviewing", status=Task.Status.CLAIMED) for _ in range(_REVIEW_WIDTH)]

    @staticmethod
    def _admitted(task: Task) -> bool:
        task.refresh_from_db()
        return task.admitted_at is not None


class TestPeriodicMaintenanceDispatch(_AdmissionCase):
    def test_a_task_outside_the_loop_lane_waits_at_the_shared_bound(self) -> None:
        for _ in range(_CODING_CEILING):
            self._task("coding", status=Task.Status.CLAIMED)

        task = self._task("short_describe")

        assert not self._admitted(task)
        task_dispatch_mod.execute_task.using.assert_not_called()


class TestACreatedRowDoesNotOvertakeAnOlderWaiter(_AdmissionCase):
    def test_the_older_waiter_takes_the_freed_seat_not_the_new_row(self) -> None:
        running = self._fill_the_review_lane()
        older = self._task("reviewing")
        Task.objects.filter(pk=running[0].pk).update(status=Task.Status.COMPLETED)

        newer = self._task("critic_reviewing")

        assert self._admitted(older)
        assert not self._admitted(newer)


class TestAWalkSkipsRowsAlreadyDispatched(_AdmissionCase):
    def test_the_next_walk_neither_rebooks_nor_reports_a_seated_row(self) -> None:
        first = self._task("reviewing")
        assert self._admitted(first)

        with self.assertNoLogs("teatree.core.agent_admission", level="WARNING"):
            self._task("reviewing")


class TestAHoldWrittenMidWalkIsNotSeated(_AdmissionCase):
    def setUp(self) -> None:
        super().setUp()
        post_save.disconnect(_auto_enqueue_task, sender=Task, dispatch_uid="auto_enqueue_task")
        self.addCleanup(post_save.connect, _auto_enqueue_task, sender=Task, dispatch_uid="auto_enqueue_task")

    def test_a_row_held_after_the_walk_took_its_snapshot_is_not_enqueued(self) -> None:
        first = self._task("coding")
        held = self._task("coding", ticket=Ticket.objects.create())
        hold_until = timezone.now() + dt.timedelta(hours=3)

        def hold_the_second_row(_ticket: Ticket) -> bool:
            Task.objects.filter(pk=held.pk).update(not_before=hold_until)
            return True

        with patch.object(Ticket, "has_dispatchable_overlay", autospec=True, side_effect=hold_the_second_row):
            assert admit_waiting_tasks(at="test") == [first.pk]

        held.refresh_from_db()
        assert held.admitted_at is None
        assert held.not_before == hold_until


class TestAFreedSeatIsRefilledInTheSameSave(_AdmissionCase):
    def test_a_task_reaching_a_terminal_state_admits_the_oldest_waiter(self) -> None:
        running = self._fill_the_review_lane()
        waiting = self._task("reviewing")
        assert not self._admitted(waiting)

        running[0].fail(reason="agent exited", by_holder=True)

        assert self._admitted(waiting)

    def test_inserting_task_history_does_not_dispatch_waiting_work(self) -> None:
        running = self._fill_the_review_lane()
        waiting = self._task("reviewing")
        assert not self._admitted(waiting)
        Task.objects.filter(pk=running[0].pk).update(status=Task.Status.COMPLETED)

        self._task("reviewing", status=Task.Status.COMPLETED, ticket=Ticket.objects.create())

        assert not self._admitted(waiting)
        assert drain_queue_body()["enqueued"] == [waiting.pk]


class TestTheDrainAdmitsExpeditedWorkFirst(_AdmissionCase):
    def setUp(self) -> None:
        super().setUp()
        post_save.disconnect(_auto_enqueue_task, sender=Task, dispatch_uid="auto_enqueue_task")
        self.addCleanup(post_save.connect, _auto_enqueue_task, sender=Task, dispatch_uid="auto_enqueue_task")

    def _one_free_seat_two_waiters(self, *, expedited: bool) -> tuple[Task, Task]:
        for _ in range(_CODING_CEILING - 1):
            self._task("coding", status=Task.Status.CLAIMED)
        older = self._task("coding")
        newer = self._task("planning", ticket=Ticket.objects.create(extra=due_today(expedited=expedited)))
        return older, newer

    def test_a_newer_expedited_row_takes_the_last_seat(self) -> None:
        older, newer = self._one_free_seat_two_waiters(expedited=True)

        assert drain_queue_body()["enqueued"] == [newer.pk]
        assert not self._admitted(older)

    def test_control_without_the_flag_the_older_row_goes_first(self) -> None:
        older, newer = self._one_free_seat_two_waiters(expedited=False)

        assert drain_queue_body()["enqueued"] == [older.pk]
        assert not self._admitted(newer)

    def test_full_reviews_leave_the_expedited_push_reachable_behind_an_older_review(self) -> None:
        self._fill_the_review_lane()
        older_review = self._task("reviewing")
        shipping = self._task("shipping", ticket=Ticket.objects.create(extra=due_today()))

        assert drain_queue_body()["enqueued"] == []
        assert not self._admitted(older_review)
        assert not self._admitted(shipping)

    def test_a_shipping_and_reviewing_claim_leave_room_for_another_review(self) -> None:
        self._task("shipping", status=Task.Status.CLAIMED)
        self._task("reviewing", status=Task.Status.CLAIMED)
        waiting = self._task("reviewing")

        assert drain_queue_body()["enqueued"] == [waiting.pk]
        assert self._admitted(waiting)

    def test_retiring_work_obeys_the_measured_shared_count(self) -> None:
        shipping = [self._task("shipping", ticket=Ticket.objects.create()) for _ in range(5)]

        assert drain_queue_body()["enqueued"] == [task.pk for task in shipping[:3]]
        assert all(self._admitted(task) for task in shipping[:3])
        assert not self._admitted(shipping[3])


class TestTheDrainServesStartedPullRequests(_AdmissionCase):
    def setUp(self) -> None:
        super().setUp()
        post_save.disconnect(_auto_enqueue_task, sender=Task, dispatch_uid="auto_enqueue_task")
        self.addCleanup(post_save.connect, _auto_enqueue_task, sender=Task, dispatch_uid="auto_enqueue_task")

    def _fill_coding_lane(self) -> None:
        for _ in range(_CODING_CEILING - 1):
            self._task("coding", status=Task.Status.CLAIMED)

    def test_started_pull_request_precedes_older_coding_task(self) -> None:
        self._fill_coding_lane()
        older = self._task("coding")
        ticket = Ticket.objects.create()
        started = self._task("coding", ticket=ticket)
        PullRequest.objects.record_opened(ticket=ticket, url="https://github.com/example-org/example-repo/pull/7")

        assert drain_queue_body()["enqueued"] == [started.pk]
        assert not self._admitted(older)

    def test_started_planning_pull_request_precedes_unstarted_coding_task(self) -> None:
        self._fill_coding_lane()
        unstarted = self._task("coding")
        started_ticket = Ticket.objects.create()
        first = self._task("scoping", status=Task.Status.COMPLETED, ticket=started_ticket)
        Task.objects.filter(pk=first.pk).update(admitted_at=timezone.now() - dt.timedelta(hours=2))
        started = self._task("planning", ticket=started_ticket)
        PullRequest.objects.record_opened(
            ticket=started_ticket, url="https://github.com/example-org/example-repo/pull/13"
        )

        assert drain_queue_body()["enqueued"] == [started.pk]
        assert not self._admitted(unstarted)

    def test_oldest_started_pull_request_precedes_older_task_row(self) -> None:
        self._fill_coding_lane()
        newer_ticket = Ticket.objects.create()
        older_ticket = Ticket.objects.create()
        newer = self._task("coding", ticket=newer_ticket)
        older = self._task("coding", ticket=older_ticket)
        PullRequest.objects.record_opened(ticket=newer_ticket, url="https://github.com/example-org/example-repo/pull/8")
        PullRequest.objects.record_opened(ticket=older_ticket, url="https://github.com/example-org/example-repo/pull/9")
        first = self._task("planning", status=Task.Status.COMPLETED, ticket=older_ticket)
        second = self._task("planning", status=Task.Status.COMPLETED, ticket=newer_ticket)
        Task.objects.filter(pk=first.pk).update(admitted_at=timezone.now() - dt.timedelta(days=3))
        Task.objects.filter(pk=second.pk).update(admitted_at=timezone.now() - dt.timedelta(days=1))

        assert drain_queue_body()["enqueued"] == [older.pk]
        assert not self._admitted(newer)

    def test_oldest_started_pull_request_wins_in_review_lane(self) -> None:
        for _ in range(3):
            self._task("shipping", status=Task.Status.CLAIMED)
        newer_ticket = Ticket.objects.create()
        older_ticket = Ticket.objects.create()
        newer = self._task("shipping", ticket=newer_ticket)
        older = self._task("shipping", ticket=older_ticket)
        PullRequest.objects.record_opened(
            ticket=newer_ticket, url="https://github.com/example-org/example-repo/pull/11"
        )
        PullRequest.objects.record_opened(
            ticket=older_ticket, url="https://github.com/example-org/example-repo/pull/12"
        )
        first = self._task("planning", status=Task.Status.COMPLETED, ticket=older_ticket)
        second = self._task("planning", status=Task.Status.COMPLETED, ticket=newer_ticket)
        Task.objects.filter(pk=first.pk).update(admitted_at=timezone.now() - dt.timedelta(days=3))
        Task.objects.filter(pk=second.pk).update(admitted_at=timezone.now() - dt.timedelta(days=1))

        assert drain_queue_body()["enqueued"] == [older.pk]
        assert not self._admitted(newer)

    def test_expedited_precedes_started_pull_request_and_unstarted_ticket(self) -> None:
        self._fill_coding_lane()
        started_ticket = Ticket.objects.create()
        started = self._task("coding", ticket=started_ticket)
        PullRequest.objects.record_opened(
            ticket=started_ticket, url="https://github.com/example-org/example-repo/pull/10"
        )
        expedited = self._task("planning", ticket=Ticket.objects.create(extra=due_today()))

        assert drain_queue_body()["enqueued"] == [expedited.pk]
        assert not self._admitted(started)

    def _started_coding_task(self) -> Task:
        started_ticket = Ticket.objects.create()
        started = self._task("coding", ticket=started_ticket)
        PullRequest.objects.record_opened(
            ticket=started_ticket, url="https://github.com/example-org/example-repo/pull/14"
        )
        return started

    def test_expedited_precedes_started_pull_request_and_continuing_work(self) -> None:
        self._fill_coding_lane()
        started = self._started_coding_task()
        expedited = self._task("coding", ticket=Ticket.objects.create(extra=due_today()))

        assert drain_queue_body()["enqueued"] == [expedited.pk]
        assert not self._admitted(started)

    def test_expedited_planning_precedes_started_pull_request_even_after_a_day(self) -> None:
        self._fill_coding_lane()
        expedited = self._task("planning", ticket=Ticket.objects.create(extra=due_today()))
        Task.objects.filter(pk=expedited.pk).update(created_at=timezone.now() - dt.timedelta(hours=25))
        started = self._started_coding_task()

        assert drain_queue_body()["enqueued"] == [expedited.pk]
        assert not self._admitted(started)

    def test_started_review_precedes_pr_less_review_at_the_same_score(self) -> None:
        for _ in range(3):
            self._task("reviewing", status=Task.Status.CLAIMED)
        pr_less = self._task("reviewing")
        started_ticket = Ticket.objects.create()
        started = self._task("reviewing", ticket=started_ticket)
        PullRequest.objects.record_opened(
            ticket=started_ticket, url="https://github.com/example-org/example-repo/pull/302"
        )

        assert drain_queue_body()["enqueued"] == [started.pk]
        assert not self._admitted(pr_less)


class TestManyLivePullRequestsDoNotHoldAStart(_AdmissionCase):
    def setUp(self) -> None:
        super().setUp()
        post_save.disconnect(_auto_enqueue_task, sender=Task, dispatch_uid="auto_enqueue_task")
        self.addCleanup(post_save.connect, _auto_enqueue_task, sender=Task, dispatch_uid="auto_enqueue_task")

    def _open_prs(self, count: int) -> list[Ticket]:
        tickets = [Ticket.objects.create() for _ in range(count)]
        for index, ticket in enumerate(tickets):
            PullRequest.objects.record_opened(
                ticket=ticket, url=f"https://github.com/example-org/example-repo/pull/{index + 40}"
            )
        return tickets

    def test_three_ordinary_starts_leave_an_expedited_seat_despite_twenty_live_pull_requests(self) -> None:
        self._open_prs(20)
        starters = [self._task("coding", ticket=Ticket.objects.create()) for _ in range(3)]
        reserved_out = self._task("coding", ticket=Ticket.objects.create())

        assert drain_queue_body()["enqueued"] == [task.pk for task in starters]
        assert not self._admitted(reserved_out)
        assert all(self._admitted(task) for task in starters)
        assert [Task.objects.claim_next_pending(claimed_by="worker") for _ in starters] == starters
        assert all(Task.objects.get(pk=task.pk).status == Task.Status.CLAIMED for task in starters)


class TestAFrozenFactoryAdmitsNothing(_AdmissionCase):
    def setUp(self) -> None:
        super().setUp()
        post_save.disconnect(_auto_enqueue_task, sender=Task, dispatch_uid="auto_enqueue_task")
        self.addCleanup(post_save.connect, _auto_enqueue_task, sender=Task, dispatch_uid="auto_enqueue_task")

    def test_the_off_posture_withholds_every_waiting_row(self) -> None:
        waiting = self._task("reviewing")
        ModeOverride.objects.set_override("off", reason="test: the operator stopped the fleet")

        assert admit_waiting_tasks(at="test") == []
        assert not self._admitted(waiting)

    def test_control_an_admitting_fleet_admits_the_same_row(self) -> None:
        waiting = self._task("reviewing")

        assert admit_waiting_tasks(at="test") == [waiting.pk]


class TestARepeatedAdmissionBlockIsLoggedOncePerWindow(_AdmissionCase):
    def setUp(self) -> None:
        super().setUp()
        frozen_clock = patch.object(throttled_log, "time", types.SimpleNamespace(monotonic=lambda: 1_000.0))
        frozen_clock.start()
        self.addCleanup(frozen_clock.stop)

    def _levels_of_two_walks(self, announcement: str) -> list[str]:
        with self.assertLogs("teatree.core.task_dispatch", level="DEBUG") as logs:
            admit_waiting_tasks(at="test")
            admit_waiting_tasks(at="test")
        return [record.levelname for record in logs.records if announcement in record.getMessage()]

    def test_withholding_every_headless_admission_is_announced_once(self) -> None:
        ModeOverride.objects.set_override("off", reason="test: the operator stopped the fleet")

        assert self._levels_of_two_walks("Withholding headless admission") == ["INFO", "DEBUG"]

    def test_admitting_only_the_owners_messages_is_announced_once(self) -> None:
        LoopState.objects.pause("dispatch")

        assert self._levels_of_two_walks("Admitting only the owner's messages") == ["INFO", "DEBUG"]


class TestOwnerQuestionsShareTheMeasuredBound(_AdmissionCase):
    """The owner's Slack question is seated beside coding, never behind it and never in the review seats."""

    def _fill_the_coding_lane(self) -> None:
        for _ in range(_CODING_CEILING):
            self._task("coding", status=Task.Status.CLAIMED)

    def test_an_answering_task_waits_while_the_shared_bound_is_full(self) -> None:
        self._fill_the_coding_lane()
        assert not self._admitted(self._task("coding")), "control: the coding lane is really full"

        question = self._task("answering")

        assert not self._admitted(question)
        task_dispatch_mod.execute_task.using.assert_not_called()

    def test_physical_pressure_refuses_every_new_phase(self) -> None:
        overloaded = Decision(0, "pressure: cpu.busy", 4, hold=True, inputs={})
        with patch.object(gate_mod, "read_capacity", return_value=overloaded):
            coding = self._task("coding")
            question = self._task("answering")

        assert not self._admitted(coding)
        assert not self._admitted(question)

    def test_a_spent_token_budget_still_refuses_an_owner_question(self) -> None:
        spent = QuotaSignal(
            fresh=True,
            all_accounts_exhausted=True,
            weekly_utilization=1.0,
            short_utilization=1.0,
            seconds_to_weekly_reset=100.0,
        )
        with patch.object(gate_mod, "read_quota_signal", return_value=spent):
            question = self._task("answering")

        assert not self._admitted(question)

    def test_a_flood_of_answering_tasks_seats_only_the_answering_width(self) -> None:
        flood = [self._task("answering") for _ in range(4 + 3)]

        seated = [self._admitted(task) for task in flood]

        assert seated == [True] * 3 + [False] * 4

    def test_a_flood_of_answering_tasks_cannot_add_separate_class_seats(self) -> None:
        for _ in range(4 + 3):
            self._task("answering")

        coding = [self._task("coding") for _ in range(_CODING_CEILING)]
        reviews = [self._task("reviewing") for _ in range(_REVIEW_WIDTH)]
        shipping = self._task("shipping")

        assert not any(self._admitted(task) for task in (*coding, *reviews, shipping))

    def test_full_shared_occupancy_refuses_an_owner_question(self) -> None:
        self._fill_the_review_lane()
        self._task("shipping", status=Task.Status.CLAIMED)

        assert not self._admitted(self._task("answering"))


class TestAWaitingRowSaysWhyItWaits(_AdmissionCase):
    def test_a_refused_row_and_a_row_behind_a_held_checkout_each_record_their_reason_once(self) -> None:
        for _ in range(_CODING_CEILING):
            self._task("coding", status=Task.Status.CLAIMED)
        refused = self._task("coding")
        held = Worktree.objects.create(
            ticket=Ticket.objects.create(),
            repo_path="repo",
            branch="held",
            occupied_by="session:live",
            occupancy_expires_at=timezone.now() + dt.timedelta(hours=1),
        )
        behind = self._task("coding", ticket=held.ticket)

        admit_waiting_tasks(at="test")
        admit_waiting_tasks(at="test")

        reasons = {task.pk: [(a.error, a.park_repeats) for a in task.attempts.all()] for task in (refused, behind)}
        assert [error.startswith(ADMISSION_HELD_PREFIX) for error, _ in reasons[refused.pk]] == [True]
        assert reasons[behind.pk] == [(f"{ADMISSION_HELD_PREFIX}its ticket's checkout is held by session:live", 0)]

    def test_a_row_held_at_the_measured_count_is_seated_once_the_count_rises(self) -> None:
        for _ in range(_CODING_CEILING):
            self._task("coding", status=Task.Status.CLAIMED)
        waiting = self._task("coding")
        admit_waiting_tasks(at="test")
        assert not self._admitted(waiting)
        assert waiting.attempts.get().error.startswith(ADMISSION_HELD_PREFIX)

        count = _CODING_CEILING + 2
        raised = Decision(count, "headroom", count, hold=False, inputs={})
        persisted = {"count": count, "reason": "headroom"}
        with (
            patch.object(gate_mod, "read_capacity", return_value=raised),
            patch.object(measured_runtime, "_fresh_state", lambda now: {**persisted, "decided_at": now}),
            patch.object(hooks, "capacity", lambda: RunPlaces(count)),
        ):
            assert admit_waiting_tasks(at="test") == [waiting.pk]


class TestAStaleRowIsRetiredInsteadOfSeated(_AdmissionCase):
    def setUp(self) -> None:
        super().setUp()
        post_save.disconnect(_auto_enqueue_task, sender=Task, dispatch_uid="auto_enqueue_task")
        self.addCleanup(post_save.connect, _auto_enqueue_task, sender=Task, dispatch_uid="auto_enqueue_task")

    def test_the_walk_seats_the_live_row_and_retires_the_stale_ones_without_nesting_a_walk(self) -> None:
        merged = Ticket.objects.create(state=Ticket.State.MERGED)
        stale = [self._task("testing", ticket=merged), self._task("coding", ticket=merged)]
        live = self._task("testing", ticket=Ticket.objects.create(state=Ticket.State.CODED))
        post_save.connect(_auto_enqueue_task, sender=Task, dispatch_uid="auto_enqueue_task")

        with patch.object(gate_mod, "agent_admission_verdict", wraps=gate_mod.agent_admission_verdict) as verdicts:
            assert admit_waiting_tasks(at="test") == [live.pk]

        assert verdicts.call_count == 1
        for task in stale:
            task.refresh_from_db()
            assert task.status == Task.Status.FAILED
            assert task.admitted_at is None
            assert task.failure_reason.startswith("superseded: admission (test): the ticket is merged")


class TestLoopTasksSeatOutsideTheSharedBound(_AdmissionCase):
    """Periodic tasks and staged reviews can book outside the measured bound."""

    def setUp(self) -> None:
        super().setUp()
        post_save.disconnect(_auto_enqueue_task, sender=Task, dispatch_uid="auto_enqueue_task")
        self.addCleanup(post_save.connect, _auto_enqueue_task, sender=Task, dispatch_uid="auto_enqueue_task")
        self.lines = pinned_capacity_inputs()
        self.cpu_hold = ""
        measured = patch.object(
            gate_mod,
            "read_capacity",
            side_effect=lambda _running: Decision(
                _CODING_CEILING,
                self.cpu_hold or "headroom",
                _CODING_CEILING,
                hold=bool(self.cpu_hold),
                inputs=self.lines,
            ),
        )
        measured.start()
        self.addCleanup(measured.stop)
        for _ in range(_CODING_CEILING):
            self._task("coding", status=Task.Status.CLAIMED)

    def _row(self, phase: str, *, role: str = Ticket.Role.AUTHOR, extra: dict[str, str] | None = None) -> Task:
        return self._task(phase, ticket=Ticket.objects.create(role=role, extra=extra or {}))

    def _colleague_review(self) -> Task:
        return self._row("reviewing", role=Ticket.Role.REVIEWER)

    def _own_review(self) -> Task:
        return self._row("reviewing", role=Ticket.Role.REVIEWER, extra={ORIGIN_KEY: OWN})

    def _every_kind_of_loop_row(self) -> list[Task]:
        return [
            *(self._row(phase) for phase in (*_phase_per_queued_loop(), *_LOOP_PHASES_BEYOND_THE_DECLARED)),
            self._colleague_review(),
            self._own_review(),
        ]

    def _queue_of(self, task: Task) -> str:
        task_dispatch_mod.execute_task.reset_mock()
        enqueue_execution(task.pk, task.phase)
        return task_dispatch_mod.execute_task.using.call_args.kwargs["queue_name"]

    def test_a_loop_task_and_a_colleague_review_are_seated_in_one_pass_while_the_bound_is_full(self) -> None:
        coding = self._row("coding")
        architectural = self._row("architectural_review")
        review = self._colleague_review()

        assert set(admit_waiting_tasks(at="test")) == {architectural.pk, review.pk}
        assert not self._admitted(coding)

    def test_every_kind_of_loop_task_is_seated_in_one_pass_while_the_bound_is_full(self) -> None:
        coding = self._row("coding")
        rows = self._every_kind_of_loop_row()

        assert set(admit_waiting_tasks(at="test")) == {row.pk for row in rows}
        assert not self._admitted(coding)

    def test_all_reviews_are_staged_while_the_periodic_places_are_booked(self) -> None:
        coding = self._row("coding")
        periodic = [self._row(phase) for phase in _phase_per_queued_loop()]
        reviews = [self._colleague_review() for _ in range(9)] + [self._own_review() for _ in range(9)]

        assert set(admit_waiting_tasks(at="test")) == {row.pk for row in (*periodic, *reviews)}
        assert not self._admitted(coding)

    def test_every_seated_loop_task_is_enqueued_on_the_loop_lane_queue_and_no_other_row_is(self) -> None:
        assert self._queue_of(self._colleague_review()) == LOOP_LANE_TASK_QUEUE
        assert self._queue_of(self._row("escalation_composing")) == LOOP_LANE_TASK_QUEUE
        assert self._queue_of(self._row("reviewing", role=Ticket.Role.AUTHOR)) == CHEAP_TASK_QUEUE
        assert self._queue_of(self._row("coding")) == DEFAULT_TASK_QUEUE

    def test_a_cpu_hold_narrows_nothing_in_the_lane(self) -> None:
        self.cpu_hold = "cpu.busy: 17 over the line of 12"
        rows = self._every_kind_of_loop_row()

        assert set(admit_waiting_tasks(at="test")) == {row.pk for row in rows}

    def test_a_colleague_review_is_claimed_while_the_shared_bound_is_full(self) -> None:
        review = self._colleague_review()

        assert call_command("tasks", "claim", claimed_by="worker-1", task_id=review.pk) == review.pk

    def test_the_wait_report_does_not_blame_the_shared_bound_for_a_waiting_review(self) -> None:
        review = self._colleague_review()
        coding = self._row("coding")
        verdict = gate_mod.agent_admission_verdict()

        assert verdict.claim_denied_reason(review.phase, seated=False, task_pk=review.pk) is None
        assert "measured occupancy bound reached" in str(verdict.claim_denied_reason(coding.phase, seated=False))

    def test_loop_seats_are_left_out_of_the_shared_occupancy(self) -> None:
        self._row("architectural_review")
        self._colleague_review()
        admit_waiting_tasks(at="test")

        occupied = headless_admission_status().occupied

        assert (occupied.shared, occupied.loop, occupied.total) == (_CODING_CEILING, 2, _CODING_CEILING + 2)

    def test_a_review_of_an_own_merge_request_still_waits_at_the_shared_bound(self) -> None:
        own = self._row("reviewing")

        assert admit_waiting_tasks(at="test") == []
        assert not self._admitted(own)

    def _seat_one_then_cross(self, line: str, *, crossed: dict[str, float | str | None]) -> list[Task]:
        rows = [self._row(phase) for phase in _phase_per_queued_loop()[:4]]
        real_booking = gate_mod.LoopPlace.book

        def book_then_cross(*args: object, **kwargs: object) -> bool:
            booked = real_booking(*args, **kwargs)
            self.lines[line] = crossed
            return booked

        with patch.object(gate_mod.LoopPlace, "book", side_effect=book_then_cross):
            assert len(admit_waiting_tasks(at="burst")) == 1
        return rows

    def test_a_memory_line_crossed_during_a_burst_holds_the_rest_of_the_burst(self) -> None:
        rows = self._seat_one_then_cross("memory.available", crossed=measured_line(3.0, 8.0))

        assert [self._admitted(row) for row in rows].count(True) == 1

    def test_an_inode_line_crossed_during_a_burst_holds_the_rest_of_the_burst(self) -> None:
        self.lines["disk.inodes.available"] = measured_line(50.0, 8.0)

        rows = self._seat_one_then_cross("disk.inodes.available", crossed=measured_line(8.0, 8.0))

        assert [self._admitted(row) for row in rows].count(True) == 1

    def test_a_danger_probe_that_cannot_be_read_refuses_the_rest_of_the_pass_once_like_the_walks_own_read(self) -> None:
        rows = [self._row(phase) for phase in _phase_per_queued_loop()[:4]]
        verdict = gate_mod.agent_admission_verdict()

        with (
            patch.object(gate_mod, "read_capacity", side_effect=OSError("probe down")) as probe,
            patch.object(gate_mod, "admission_unmeasured") as alert,
            self.assertLogs("teatree.core.agent_admission", level="WARNING") as logs,
        ):
            seated = [verdict.admit(row.pk, row.phase, at="burst") for row in rows]

        assert seated == [False] * len(rows)
        assert probe.call_count == 1
        alert.assert_called_once_with("headless", error=probe.side_effect)
        assert any("admission unmeasured (probe raised OSError)" in line for line in logs.output)
        assert not any(self._admitted(row) for row in rows)

    def test_control_a_danger_probe_that_answers_without_its_lines_is_judged_as_the_walks_own_read_is(self) -> None:
        row = self._row("docs_refresh")
        verdict = gate_mod.agent_admission_verdict()

        with patch.object(gate_mod, "read_capacity", return_value=Decision(4, "headroom", 4, hold=False, inputs={})):
            seated = verdict.admit(row.pk, row.phase, at="burst")

        assert not seated
        assert not self._admitted(row)
        assert row.attempts.latest("pk").error == f"{ADMISSION_HELD_PREFIX}{capacity_danger({})}"

    def test_a_seated_loop_task_is_held_at_its_start_by_a_line_crossed_since_its_seat(self) -> None:
        loop_row = self._row("docs_refresh")
        assert admit_waiting_tasks(at="seat") == [loop_row.pk]
        self.lines["memory.available"] = measured_line(3.0, 8.0)

        refused = gate_mod.pending_lane_denial(Task.objects.get(pk=loop_row.pk))

        assert refused is not None
        assert "danger line" in refused

    def test_every_kind_of_loop_task_waits_while_a_memory_line_is_under_its_danger_line(self) -> None:
        self.lines["memory.available"] = measured_line(3.0, 8.0)
        rows = self._every_kind_of_loop_row()

        assert admit_waiting_tasks(at="test") == []
        assert not any(self._admitted(row) for row in rows)

    def test_every_kind_of_loop_task_waits_while_the_host_is_in_peril(self) -> None:
        rows = self._every_kind_of_loop_row()
        peril = Decision(_CODING_CEILING, "peril: cpu.some", _CODING_CEILING, hold=True, inputs=self.lines)

        with patch.object(gate_mod, "read_capacity", return_value=peril):
            assert admit_waiting_tasks(at="test") == []

        assert not any(self._admitted(row) for row in rows)

    def test_every_kind_of_loop_task_waits_when_the_factory_is_frozen(self) -> None:
        rows = self._every_kind_of_loop_row()
        ModeOverride.objects.set_override("off", reason="test: the operator stopped the fleet")

        assert admit_waiting_tasks(at="test") == []
        assert not any(self._admitted(row) for row in rows)

    def test_an_aged_periodic_task_and_a_fresh_review_are_both_seated_without_competing(self) -> None:
        self._task("dogfood_smoke", status=Task.Status.CLAIMED)
        review = self._colleague_review()
        architectural = self._row("architectural_review")
        Task.objects.filter(pk=architectural.pk).update(created_at=timezone.now() - dt.timedelta(hours=13))

        assert set(admit_waiting_tasks(at="test")) == {architectural.pk, review.pk}

    def test_a_full_shared_bound_is_not_reported_as_refusing_architectural_review(self) -> None:
        with self.assertLogs("teatree.core.agent_admission", level="WARNING") as logs:
            gate_mod.agent_admission_verdict().log_denials()

        assert not any("architectural_review work" in line for line in logs.output)
        assert any("expensive work" in line for line in logs.output)


@override_settings(TASKS=tasks_setting())
class TestATeardownBacklogNeverDelaysAnotherJob(TestCase):
    """Teardown runs on its own queue: the shared executors never see it, and its executor never waits on them."""

    def setUp(self) -> None:
        for name, signal in (
            ("read_quota_signal", HEALTHY_QUOTA_SIGNAL),
            ("read_capacity", Decision(4, "headroom", 4, hold=False, inputs={})),
        ):
            probe = patch.object(gate_mod, name, return_value=signal)
            probe.start()
            self.addCleanup(probe.stop)

    @staticmethod
    def _teardown_pile() -> None:
        for _ in range(3):
            TeardownDispatch.enqueue_once(Ticket.objects.create().pk)
        DBTaskResult.objects.filter(task_path=TeardownDispatch.TASK_PATH).update(
            enqueued_at=timezone.now() - dt.timedelta(hours=1)
        )

    @staticmethod
    def _enqueued(job: DjangoTask, minutes_ago: int) -> str:
        result = job.enqueue(Ticket.objects.create().pk)
        DBTaskResult.objects.filter(pk=result.id).update(enqueued_at=timezone.now() - dt.timedelta(minutes=minutes_ago))
        return job.module_path

    @staticmethod
    def _claim_order(*queues: str) -> list[str]:
        return list(DBTaskResult.objects.ready().filter(queue_name__in=queues).values_list("task_path", flat=True))

    def test_an_admitted_task_enqueued_after_a_teardown_pile_is_claimed_first(self) -> None:
        self._teardown_pile()
        ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR)

        review = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="reviewing")

        picked = DBTaskResult.objects.ready().filter(queue_name__in=SHARED_QUEUES).first()
        assert picked is not None
        assert (picked.task_path, picked.args_kwargs["args"]) == (execute_task.module_path, [review.pk, "reviewing"])

    def test_the_shared_executors_claim_ship_and_provision_and_never_a_teardown(self) -> None:
        self._teardown_pile()
        ship = self._enqueued(execute_ship, minutes_ago=2)
        provision = self._enqueued(execute_provision, minutes_ago=1)

        assert self._claim_order(*SHARED_QUEUES) == [ship, provision]

    def test_the_teardown_executor_claims_a_teardown_while_shared_jobs_stay_ready(self) -> None:
        self._enqueued(execute_ship, minutes_ago=120)
        self._enqueued(execute_provision, minutes_ago=120)
        self._teardown_pile()

        assert self._claim_order(TEARDOWN_TASK_QUEUE) == [TeardownDispatch.TASK_PATH] * 3

    def test_two_lifecycle_jobs_keep_their_arrival_order(self) -> None:
        provision = self._enqueued(execute_provision, minutes_ago=2)
        ship = self._enqueued(execute_ship, minutes_ago=1)

        assert self._claim_order(*SHARED_QUEUES) == [provision, ship]


@override_settings(TASKS=tasks_setting())
class TestATaskHoldsOneQueuedJob(TestCase):
    """Offering a task again while its job waits or runs queues nothing; a finished job leaves room for a retry."""

    def setUp(self) -> None:
        for name, signal in (
            ("read_quota_signal", HEALTHY_QUOTA_SIGNAL),
            ("read_capacity", Decision(4, "headroom", 4, hold=False, inputs={})),
        ):
            probe = patch.object(gate_mod, name, return_value=signal)
            probe.start()
            self.addCleanup(probe.stop)
        post_save.disconnect(_auto_enqueue_task, sender=Task, dispatch_uid="auto_enqueue_task")
        self.addCleanup(post_save.connect, _auto_enqueue_task, sender=Task, dispatch_uid="auto_enqueue_task")

    @staticmethod
    def _task(status: str = Task.Status.PENDING) -> Task:
        ticket = Ticket.objects.create()
        return Task.objects.create(
            ticket=ticket, session=Session.objects.create(ticket=ticket), status=status, phase="coding"
        )

    @staticmethod
    def _jobs(task: Task) -> QuerySet[DBTaskResult]:
        return DBTaskResult.objects.filter(task_path=execute_task.module_path, args_kwargs__args__0=task.pk)

    def _settle(self, task: Task, status: TaskResultStatus) -> None:
        self._jobs(task).update(status=status, started_at=timezone.now() - dt.timedelta(hours=2))

    def test_a_job_waiting_or_running_blocks_a_second_one(self) -> None:
        for live in (TaskResultStatus.READY, TaskResultStatus.RUNNING):
            with self.subTest(live=live):
                task = self._task()
                assert enqueue_execution(task.pk, task.phase)
                self._settle(task, live)

                assert not enqueue_execution(task.pk, task.phase)
                assert self._jobs(task).count() == 1

    def test_a_finished_job_leaves_room_for_a_fresh_one(self) -> None:
        for finished in (TaskResultStatus.SUCCESSFUL, TaskResultStatus.FAILED):
            with self.subTest(finished=finished):
                task = self._task()
                enqueue_execution(task.pk, task.phase)
                self._settle(task, finished)

                assert enqueue_execution(task.pk, task.phase)
                assert self._jobs(task).filter(status=TaskResultStatus.READY).count() == 1

    def test_only_this_tasks_execution_job_blocks(self) -> None:
        task = self._task()
        TeardownDispatch.enqueue_once(task.pk)
        enqueue_execution(self._task().pk, "coding")

        assert enqueue_execution(task.pk, task.phase)

    def test_a_lapsed_seat_is_not_rebooked_while_its_job_waits(self) -> None:
        task = self._task()
        assert admit_waiting_tasks(at="test") == [task.pk]
        task.refresh_from_db()
        booked = task.admitted_at

        assert admit_waiting_tasks(at="test") == []
        task.refresh_from_db()
        assert task.admitted_at == booked

        lapsed = timezone.now() - dt.timedelta(minutes=6)
        Task.objects.filter(pk=task.pk).update(admitted_at=lapsed)
        assert admit_waiting_tasks(at="test") == []
        task.refresh_from_db()
        assert task.admitted_at == lapsed
        assert self._jobs(task).count() == 1

        self._settle(task, TaskResultStatus.SUCCESSFUL)
        Task.objects.filter(pk=task.pk).update(admitted_at=None)
        assert admit_waiting_tasks(at="test") == [task.pk]
        assert self._jobs(task).filter(status=TaskResultStatus.READY).count() == 1

    def test_a_completed_task_is_never_queued(self) -> None:
        task = self._task(Task.Status.COMPLETED)

        assert admit_waiting_tasks(at="test") == []
        assert not self._jobs(task).exists()

    def _hand_back_from_its_own_run(self, returned: TaskRunResult) -> Task:
        task = self._task(Task.Status.CLAIMED)
        enqueue_execution(task.pk, task.phase)
        long_ago = timezone.now() - dt.timedelta(minutes=20)
        self._jobs(task).update(status=TaskResultStatus.RUNNING, started_at=long_ago)
        Task.objects.filter(pk=task.pk).update(admitted_at=long_ago)
        post_save.connect(_auto_enqueue_task, sender=Task, dispatch_uid="auto_enqueue_task")

        task.refresh_from_db()
        record_park(task, reason=f"{CHECKPOINT_PARKED_PREFIX}round ceiling", not_before=timezone.now())
        run = self._jobs(task).get()
        run.set_successful(returned)
        task_signals.task_finished.send(sender=type(run.task.get_backend()), task_result=run.task_result)
        return task

    def test_a_round_its_own_run_hands_back_is_queued_once_that_run_finishes(self) -> None:
        task = self._hand_back_from_its_own_run({"attempt_id": 1, "exit_code": 0})

        assert self._jobs(task).filter(status=TaskResultStatus.READY).count() == 1

    def test_a_run_refused_before_it_started_does_not_queue_itself_again(self) -> None:
        task = self._hand_back_from_its_own_run({"skipped": "measured seat unavailable"})

        assert not self._jobs(task).filter(status=TaskResultStatus.READY).exists()
