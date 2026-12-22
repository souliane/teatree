"""One measured capacity across pod sizes, with priority for expedited work."""

from datetime import timedelta
from functools import partial
from pathlib import Path

import pytest
from django.utils import timezone

from teatree.agent_sandbox import demand
from teatree.agent_sandbox.bridge import BRIDGE_DIR_SETTING
from teatree.agent_sandbox.dispatch import SlotSeats
from teatree.agent_sandbox.env_scope import RUNS_DIR_SETTING
from teatree.agent_sandbox.placement import LARGE_SEAT_NUMBER, LEASE_PREFIX, SeatPool
from teatree.core.admission import measured_runtime
from teatree.core.admission.runtime_hooks import hooks
from teatree.core.admission_governor import YieldSignal
from teatree.core.admission_in_flight import _book, live_seat_cap
from teatree.core.admission_pressure import AdmissionPressure, MeteredSignal, PressureComponent, QuotaSignal
from teatree.core.admission_priority import admission_claim_order
from teatree.core.agent_admission import headless_admission_status, pending_lane_denial
from teatree.core.factory import yield_gate
from teatree.core.management.commands.tasks import Command
from teatree.core.managers_admission import RunPlaces, record_measured_admission
from teatree.core.managers_task_claim import claim_when_admitted
from teatree.core.modelkit.phases import COORDINATING_PHASE
from teatree.core.models import LoopLease, PullRequest, Session, Task, TaskAttempt, Ticket, Worktree
from teatree.core.models.task_claim import HEARTBEAT_MATCHED_LEASE_SECONDS
from teatree.core.models.thread_binding import SessionCommand, slack_command_id
from teatree.core.task_dispatch import admit_waiting_tasks
from teatree.types import AskerLevel
from tests._competing_writes import competing_write
from tests._control_plane import measured_places
from tests._expedite_kit import due_today, expedite_rows
from tests.teatree_core.factory.test_task_retirement import _checkout
from tests.teatree_seam_default.test_headless_admission_runtime import measured_host as measured_host_fixture
from tests.teatree_seam_default.test_headless_admission_runtime import seed, tasks

pytestmark = [pytest.mark.django_db, pytest.mark.real_measured_admission]

measured_host = measured_host_fixture


@pytest.fixture
def kit(measured_host: Path, on_the_built_in_overlay: None, monkeypatch: pytest.MonkeyPatch) -> Path:
    for setting, value in (
        (demand.LARGE_PHASES_SETTING, "e2e"),
        (BRIDGE_DIR_SETTING, str(measured_host / "bridge")),
        (RUNS_DIR_SETTING, str(measured_host / "runs")),
    ):
        monkeypatch.setenv(setting, value)
    seed(measured_host, count=3, changed_at=timezone.now().timestamp())
    return measured_host


def waiting(phase: str, *, expedited: bool = False) -> Task:
    ticket = Ticket.objects.create(overlay="t3-teatree", extra=due_today(expedited=expedited))
    row = Task(ticket=ticket, session=Session.objects.create(ticket=ticket), phase=phase)
    Task.objects.bulk_create([row])
    return row


def seated(row: Task) -> bool:
    return Task.objects.get(pk=row.pk).admitted_at is not None


def follow_up() -> Task:
    second = waiting("e2e")
    parent = Task(ticket=second.ticket, session=second.session, phase="planning", status=Task.Status.COMPLETED)
    Task.objects.bulk_create([parent])
    TaskAttempt.objects.create(task=parent, ended_at=timezone.now(), exit_code=0)
    Task.objects.filter(pk=second.pk).update(parent_task=parent)
    return second


def own_fix(preferred: Task) -> None:
    Ticket.objects.filter(pk=preferred.ticket_id).update(state=Ticket.State.REVIEW_REQUESTED, role=Ticket.Role.AUTHOR)
    PullRequest.objects.create(
        ticket=preferred.ticket,
        overlay="t3-teatree",
        url="https://github.com/example/widgets/pull/42",
        repo="example/widgets",
        iid="42",
        state=PullRequest.State.OPEN,
    )


def decision_for(monkeypatch: pytest.MonkeyPatch, places: int = 1) -> None:
    decision = measured_runtime.Decision(
        places, "headroom", 12, hold=False, inputs=headless_admission_status().capacity.inputs
    )
    monkeypatch.setattr(
        measured_runtime,
        "_fresh_state",
        lambda now: {
            "count": places,
            "decided_at": now,
            "reason": decision.reason,
            "inputs": decision.inputs,
        },
    )
    monkeypatch.setattr("teatree.core.agent_admission.read_capacity", lambda _running: decision)


def claim_run(row: Task) -> str:
    return claim_when_admitted(
        partial(row.claim, claimed_by="task-worker", lease_seconds=HEARTBEAT_MATCHED_LEASE_SECONDS), task=row
    )


class TestOneMeasuredPool:
    @pytest.mark.parametrize("reverse", [True, False])
    def test_a_pod_claim_cannot_reverse_the_ranked_choice_when_there_is_one_place(
        self, kit: Path, monkeypatch: pytest.MonkeyPatch, *, reverse: bool
    ) -> None:
        decision_for(monkeypatch)
        expedited, preferred = waiting("coding", expedited=True), waiting("debugging")
        own_fix(preferred)
        Task.objects.filter(pk__in=[preferred.pk, expedited.pk]).update(admitted_at=timezone.now())
        assert headless_admission_status().capacity.count == 1
        if reverse:
            assert claim_when_admitted(
                partial(expedited.claim, claimed_by="task-worker", lease_seconds=HEARTBEAT_MATCHED_LEASE_SECONDS),
                task=expedited,
            )
            assert SlotSeats.seat_of(f"task:{expedited.pk}") is None
        claimed = Task.objects.claim_next_pending(claimed_by="task-worker", ordering=admission_claim_order())

        assert claimed == preferred

    def test_a_waiting_loop_run_never_takes_the_one_work_place(
        self, kit: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        decision_for(monkeypatch)
        expedited, review = waiting("coding", expedited=True), waiting("architectural_review")
        Task.objects.filter(pk__in=[review.pk, expedited.pk]).update(admitted_at=timezone.now())
        assert headless_admission_status().capacity.count == 1

        assert claim_run(expedited) == ""
        assert Task.objects.claim_next_pending(claimed_by="task-worker", ordering=admission_claim_order()) == review

    def test_two_continuations_compete_in_expedited_order_for_a_single_place(self, kit: Path) -> None:
        seed(kit, count=1, changed_at=timezone.now().timestamp())
        ordinary, expedited = follow_up(), follow_up()
        expedite_rows(Ticket.objects.filter(pk=expedited.ticket_id))
        admit_waiting_tasks(at="one continuation")

        assert seated(expedited)
        assert not seated(ordinary)

    def test_an_existing_expedited_booking_counts_when_another_arrives_during_contraction(
        self, kit: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ordinary, first = waiting("coding"), waiting("coding", expedited=True)
        admit_waiting_tasks(at="booking")
        assert seated(ordinary)
        assert seated(first)
        decision_for(monkeypatch, 2)
        second = waiting("coding", expedited=True)
        admit_waiting_tasks(at="shrinking")
        assert seated(first)
        assert seated(second)
        assert not seated(ordinary)
        assert claim_run(ordinary)
        assert claim_run(first) == claim_run(second) == ""

    @pytest.mark.parametrize(("phase", "value"), [("shipping", 1.0), ("coding", 0.95)])
    def test_new_pressure_after_admission_still_blocks_the_lease(
        self, kit: Path, monkeypatch: pytest.MonkeyPatch, phase: str, value: float
    ) -> None:
        decision_for(monkeypatch, 2)
        task = waiting(phase, expedited=True)
        admit_waiting_tasks(at="booked")
        assert pending_lane_denial(task) is None
        pressure = AdmissionPressure(components=(PressureComponent("quota", value, "reserve"),), shed_at=0.9)
        monkeypatch.setattr("teatree.core.agent_admission.pressure_for", lambda **_signals: pressure)
        assert claim_run(task)
        assert SlotSeats.seat_of(f"task:{task.pk}") is None

    def test_a_booked_expedited_task_held_by_pressure_cannot_block_a_shipping_claim(
        self, kit: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        decision_for(monkeypatch, 2)
        coding, shipping = waiting("coding", expedited=True), waiting("shipping")
        admit_waiting_tasks(at="booking")
        assert seated(coding)
        assert seated(shipping)
        decision_for(monkeypatch)
        pressure = AdmissionPressure(components=(PressureComponent("quota", 0.95, "reserve"),), shed_at=0.9)
        monkeypatch.setattr("teatree.core.agent_admission.pressure_for", lambda **_signals: pressure)
        assert Task.objects.claim_next_pending(claimed_by="task-worker", ordering=admission_claim_order()) == shipping

    def test_a_contraction_to_one_place_keeps_priority_for_an_expedited_arrival(
        self, kit: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        older = [waiting("coding"), waiting("coding")]
        admit_waiting_tasks(at="two ordinary places")
        assert all(seated(row) for row in older)

        decision_for(monkeypatch)
        expedited = waiting("e2e", expedited=True)
        admit_waiting_tasks(at="one task place")
        assert seated(expedited)
        assert not any(seated(row) for row in older)

    @pytest.mark.parametrize("route", ["worker", "book", "walk"])
    def test_two_running_expedited_tasks_cannot_let_a_continuation_retake_the_third_place(
        self, kit: Path, route: str
    ) -> None:
        first, second = waiting("coding", expedited=True), waiting("coding", expedited=True)
        old = follow_up()
        admit_waiting_tasks(at="booked")
        assert claim_run(first) == claim_run(second) == ""
        assert pending_lane_denial(old) is None
        new = waiting("coding", expedited=True)
        places = RunPlaces()
        if route == "walk":
            admit_waiting_tasks(at="expedited arrival")
            assert seated(new)
            assert not seated(old)
        else:
            assert places.release_excess_pending(timezone.now())
            if route == "worker":
                assert claim_run(old)
            else:
                assert not _book(old, timezone.now(), live_seat_cap(), places)

    @pytest.mark.parametrize("route", ["lease", "follow", "reader"])
    def test_a_paced_budget_also_bounds_followups_and_inflight_claims(
        self, kit: Path, monkeypatch: pytest.MonkeyPatch, route: str
    ) -> None:
        decision = measured_runtime.Decision(
            19, "headroom", 64, hold=False, inputs=headless_admission_status().capacity.inputs
        )
        measured_places(monkeypatch, 19)
        monkeypatch.setattr("teatree.core.agent_admission.read_capacity", lambda _running: decision)
        monkeypatch.setattr(hooks, "token_brakes_apply", lambda: True)
        quota = QuotaSignal(
            fresh=True,
            all_accounts_exhausted=False,
            weekly_utilization=0.75,
            short_utilization=0,
            seconds_to_weekly_reset=None,
        )
        monkeypatch.setattr("teatree.core.agent_admission._lane_budget", lambda: (quota, MeteredSignal(fresh=False)))
        status = headless_admission_status()
        assert status.capacity.count == 16
        assert status.pressure.value < status.pressure.shed_at
        booked = tasks(14)
        old = follow_up()
        if route == "reader":
            monkeypatch.setattr("teatree.core.agent_admission.run_places", lambda: None)
            Task.objects.filter(pk=old.pk).update(admitted_at=timezone.now())
            expedited = waiting("coding", expedited=True)
            admit_waiting_tasks(at="paced reader")
            assert seated(expedited)
            assert not seated(old)
        elif route == "follow":
            assert not _book(old, timezone.now(), live_seat_cap(), status.verdict().places)
        else:
            for task in booked:
                assert SlotSeats.promise(f"task:{task.pk}", lease_seconds=600)
            Task.objects.filter(pk=old.pk).update(admitted_at=timezone.now())
            assert claim_run(old)

    def test_a_coordinator_cannot_take_a_lease_after_exhausting_tokens(
        self, kit: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        coordinator = waiting(COORDINATING_PHASE)
        coordinator.slack_origin = {"asker_level": AskerLevel.ADMIN}
        coordinator.save(update_fields=["slack_origin"])
        assert pending_lane_denial(coordinator) is None
        pressure = AdmissionPressure(components=(PressureComponent("quota", 1.0, "exhausted"),), shed_at=0.9)
        monkeypatch.setattr("teatree.core.agent_admission.pressure_for", lambda **_signals: pressure)
        assert claim_run(coordinator)

    def test_a_released_continuation_cannot_book_again_ahead_of_an_expedited_arrival(
        self, kit: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        older = follow_up()
        admit_waiting_tasks(at="continuation reserved")
        assert seated(older)

        decision_for(monkeypatch)
        expedited = waiting("coding", expedited=True)
        admit_waiting_tasks(at="one place left")
        assert seated(expedited)
        assert not seated(older)

    def test_an_ordinary_continuation_cannot_take_the_expedited_place(self, kit: Path) -> None:
        tasks(2)
        ordinary, expedited = follow_up(), waiting("coding", expedited=True)
        admit_waiting_tasks(at="one expedited place")

        assert not seated(ordinary)
        assert seated(expedited)

    def test_a_coordinator_cannot_take_a_continuations_only_shared_place(self, kit: Path) -> None:
        seed(kit, count=1, changed_at=timezone.now().timestamp())
        tasks(1, phase=COORDINATING_PHASE)
        follow = follow_up()
        assert headless_admission_status().capacity.count == 1
        assert _book(follow, timezone.now(), live_seat_cap(), RunPlaces())

    def test_a_smaller_measurement_returns_the_expedited_place_from_a_pending_booking(self, kit: Path) -> None:
        seed(kit, count=5, changed_at=timezone.now().timestamp())
        live = tasks(2)
        ordinary = waiting("coding")
        admit_waiting_tasks(at="three ordinary places")
        assert seated(ordinary)

        seed(kit, count=4, changed_at=timezone.now().timestamp())
        expedited = waiting("e2e", expedited=True)
        admit_waiting_tasks(at="only two ordinary places")

        assert seated(expedited)
        assert not seated(ordinary)
        assert Task.objects.filter(pk__in=[row.pk for row in live], status=Task.Status.CLAIMED).count() == 2

    def test_the_last_ordinary_lease_after_contraction_belongs_to_the_first_ordinary_task(
        self, kit: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seed(kit, count=5, changed_at=timezone.now().timestamp())
        running, higher, lower = [waiting("coding") for _ in range(3)]
        admit_waiting_tasks(at="three ordinary places")
        assert all(seated(row) for row in (running, higher, lower))

        assert claim_run(running) == ""
        decision_for(monkeypatch, 4)
        assert RunPlaces.available() == 4
        assert claim_run(lower)
        assert SlotSeats.seat_of(f"task:{lower.pk}") is None
        assert claim_run(higher) == ""

    def test_shrinking_keeps_an_own_fix_ahead_of_an_earlier_ordinary_booking(
        self, kit: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        older = waiting("coding")
        admit_waiting_tasks(at="one booking")
        higher = waiting("debugging")
        own_fix(higher)
        admit_waiting_tasks(at="two bookings")
        assert seated(older)
        assert seated(higher)
        decision_for(monkeypatch, 2)
        expedited = waiting("coding", expedited=True)
        admit_waiting_tasks(at="contraction")

        assert seated(higher)
        assert seated(expedited)
        assert not seated(older)

    @pytest.mark.parametrize("route", ["claim", "worker", "manual"])
    def test_an_ineligible_own_fix_cannot_block_the_reserved_lease(
        self, kit: Path, monkeypatch: pytest.MonkeyPatch, route: str
    ) -> None:
        seed(kit, count=5, changed_at=timezone.now().timestamp())
        first, second = waiting("coding"), waiting("coding")
        admit_waiting_tasks(at="two running")
        assert claim_run(first) == claim_run(second) == ""
        higher, expedited = waiting("debugging"), waiting("coding", expedited=True)
        own_fix(higher)
        admit_waiting_tasks(at="two booked")
        assert seated(higher)
        assert seated(expedited)
        decision_for(monkeypatch, 4)

        if route == "manual":
            assert Command()._claim_next_task(claimed_by="task-worker") == expedited
        elif route == "claim":
            assert (
                Task.objects.claim_next_pending(claimed_by="task-worker", ordering=admission_claim_order()) == expedited
            )
        else:
            assert claim_run(expedited) == ""

    def test_an_outstanding_job_cannot_rebook_between_release_and_expedited_admission(
        self, kit: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ordinary = waiting("coding")
        admit_waiting_tasks(at="booked")
        assert seated(ordinary)
        decision_for(monkeypatch)
        expedited = waiting("coding", expedited=True)
        places = RunPlaces()
        assert places.release_excess_pending(timezone.now())
        assert not record_measured_admission(Task.objects.all(), ordinary.pk, 1, places=places)
        assert record_measured_admission(Task.objects.all(), expedited.pk, 1, places=places)

    def test_retaining_an_expedited_task_with_unpushed_work_does_not_reserve_its_place(
        self, kit: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        decision_for(monkeypatch)
        expedited = waiting("coding", expedited=True)
        Ticket.objects.filter(pk=expedited.ticket_id).update(state=Ticket.State.MERGED)
        ordinary = waiting("coding")
        expedited.ticket.refresh_from_db()
        with _checkout(expedited.ticket):
            admit_waiting_tasks(at="superseded with work")
            assert Task.objects.get(pk=expedited.pk).status == Task.Status.PENDING
            assert not seated(expedited)
            assert seated(ordinary)

    @pytest.mark.parametrize("booked", [True, False])
    def test_an_expedited_task_blocked_by_pressure_does_not_preempt_shipping(
        self, kit: Path, monkeypatch: pytest.MonkeyPatch, *, booked: bool
    ) -> None:
        decision_for(monkeypatch)
        shipping = waiting("shipping")
        if booked:
            admit_waiting_tasks(at="booking")
            assert seated(shipping)
        expedited = waiting("coding", expedited=True)
        pressure = AdmissionPressure(components=(PressureComponent("quota", 0.95, "reserve"),), shed_at=0.9)
        monkeypatch.setattr("teatree.core.agent_admission.pressure_for", lambda **_signals: pressure)
        admit_waiting_tasks(at="shed expensive work")
        assert not seated(expedited)
        assert seated(shipping)

    @pytest.mark.parametrize("stage", ["released", "reader", "before-drain"])
    def test_a_worker_past_its_admission_check_defers_to_the_expedited_arrival(
        self, kit: Path, monkeypatch: pytest.MonkeyPatch, stage: str
    ) -> None:
        decision_for(monkeypatch)
        ordinary = waiting("coding")
        admit_waiting_tasks(at="booked")
        assert seated(ordinary)
        assert pending_lane_denial(ordinary) is None
        expedited = waiting("coding", expedited=True)
        if stage == "released":
            assert RunPlaces().release_excess_pending(timezone.now())
        elif stage == "reader":
            with monkeypatch.context() as reader:
                reader.setattr("teatree.core.agent_admission.run_places", lambda: None)
                admit_waiting_tasks(at="reader")
        assert claim_run(ordinary)
        assert SlotSeats.seat_of(f"task:{ordinary.pk}") is None
        admit_waiting_tasks(at="worker")
        assert seated(expedited)
        assert claim_run(expedited) == ""

    @pytest.mark.parametrize("when", ["before", "after"])
    def test_an_expedited_booking_does_not_count_against_its_requester_during_claim(
        self, kit: Path, monkeypatch: pytest.MonkeyPatch, when: str
    ) -> None:
        decision_for(monkeypatch)
        first, second = waiting("coding", expedited=True), waiting("coding", expedited=True)
        for row, name in ((first, "one"), (second, "two")):
            Ticket.objects.filter(pk=row.ticket_id).update(requested_by=name)
        admit_waiting_tasks(at="one place")
        assert seated(first)
        assert not seated(second)
        if when == "after":
            admit_waiting_tasks(at="same queue")
        winner = Task.objects.claim_next_pending(claimed_by="worker", ordering=admission_claim_order())
        assert winner == first
        assert SlotSeats.seat_of(f"task:{first.pk}") is not None

    def test_a_seated_eval_uses_no_pod_when_the_task_worker_arrives_first(
        self, kit: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        decision_for(monkeypatch)
        evaluation, coding = waiting("evals"), waiting("coding")
        admit_waiting_tasks(at="one task place")
        assert seated(evaluation)
        assert seated(coding)
        assert claim_run(coding) == ""
        assert SlotSeats.seat_of(f"task:{coding.pk}") is not None

    @pytest.mark.parametrize("route", ["booked", "followup", "manual"])
    def test_an_expedited_task_that_cannot_start_does_not_evict_the_owners_answer(
        self, kit: Path, monkeypatch: pytest.MonkeyPatch, route: str
    ) -> None:
        decision_for(monkeypatch)
        answer = waiting("answering")
        SessionCommand.objects.create(
            command_id=slack_command_id("t3-teatree", "D1", "9.9"),
            ticket=answer.ticket,
            task=answer,
            text="and the other one?",
            outcome="queued_followup",
        )
        if route == "booked":
            Task.objects.filter(pk=answer.pk).update(admitted_at=timezone.now())
        coding = follow_up() if route == "followup" else waiting("coding", expedited=True)
        if route == "followup":
            Task.objects.filter(pk=coding.pk).update(phase="coding")
            coding.refresh_from_db()
        monkeypatch.setattr(yield_gate, "read_yield_signal", lambda: YieldSignal(completed=2, failed=21))
        assert yield_gate.yield_collapse_denial(coding)
        assert not yield_gate.yield_collapse_denial(answer)
        if route == "manual":
            assert Task.objects.claim_next_pending(claimed_by="worker", ordering=admission_claim_order()) == answer
            return
        if route == "followup":
            admit_waiting_tasks(at="parent done")
            assert not seated(coding)
            assert seated(answer)
        assert pending_lane_denial(answer) is None
        admit_waiting_tasks(at="yield collapsed")
        assert seated(answer)
        assert not seated(coding)
        assert claim_run(answer) == ""

    def test_a_new_checkout_holder_releases_the_pending_booking_during_contraction(
        self, kit: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        decision_for(monkeypatch, 2)
        first, second = waiting("coding", expedited=True), waiting("coding")
        admit_waiting_tasks(at="two places")
        assert seated(first)
        assert seated(second)
        Worktree.objects.create(
            ticket=first.ticket,
            repo_path="first",
            branch="work",
            occupied_by="another-worker",
            occupancy_expires_at=timezone.now() + timedelta(minutes=10),
        )
        decision_for(monkeypatch)
        admit_waiting_tasks(at="checkout claimed elsewhere")
        assert seated(second)
        assert not seated(first)
        assert claim_run(first)
        assert claim_run(second) == ""

    def test_a_collapse_after_booking_refuses_the_lease(self, kit: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        decision_for(monkeypatch)
        coding = waiting("coding")
        assert pending_lane_denial(coding) is None
        monkeypatch.setattr(yield_gate, "read_yield_signal", lambda: YieldSignal(completed=2, failed=21))
        assert claim_run(coding)
        coding.refresh_from_db()
        assert coding.status == Task.Status.PENDING

    @pytest.mark.parametrize("phase", ["architectural_review", "evals"])
    def test_a_loop_hold_keeps_the_last_physical_place_for_eligible_work(
        self, kit: Path, monkeypatch: pytest.MonkeyPatch, phase: str
    ) -> None:
        decision_for(monkeypatch)
        loop, coding = waiting(phase, expedited=True), waiting("coding")
        admit_waiting_tasks(at="memory measured")
        assert seated(loop)
        assert seated(coding)
        decision = measured_runtime.Decision(1, "holding: memory.available", 12, hold=True, inputs={})
        monkeypatch.setattr("teatree.core.agent_admission.read_capacity", lambda _running: decision)
        monkeypatch.setattr(
            measured_runtime,
            "_fresh_state",
            lambda now: {"count": 1, "decided_at": now, "reason": decision.reason, "hold": True, "inputs": {}},
        )
        assert pending_lane_denial(loop)
        assert claim_run(loop)
        assert pending_lane_denial(coding) is None
        assert claim_run(coding) == ""

    def test_a_reader_keeps_the_followup_place_a_worker_would_keep(
        self, kit: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        decision_for(monkeypatch, 3)
        tasks(1)
        ordinary, continuation = waiting("coding"), follow_up()
        monkeypatch.setattr(measured_runtime, "run_places", lambda: None)
        monkeypatch.setattr("teatree.core.agent_admission.run_places", lambda: None)
        admit_waiting_tasks(at="reader")
        assert seated(continuation)
        assert not seated(ordinary)

    def test_the_second_booked_requester_can_claim_before_the_first_one_starts(
        self, kit: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        decision_for(monkeypatch, 2)
        rows = [waiting("coding", expedited=True) for _ in range(3)]
        for row, name in zip(rows, ("one", "one", "two"), strict=True):
            Ticket.objects.filter(pk=row.ticket_id).update(requested_by=name)
        admit_waiting_tasks(at="booking")
        first, second = [row for row in rows if seated(row)]
        assert first == rows[0]
        admit_waiting_tasks(at="same contenders")
        assert seated(second)
        assert claim_run(second) == ""

    def test_a_waiting_short_task_never_reserves_a_pod_it_will_not_lease(
        self, kit: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        decision_for(monkeypatch, 2)
        loop = waiting("architectural_review")
        assert pending_lane_denial(loop) is None
        assert claim_run(loop) == ""
        short, coding = waiting("short_describe", expedited=True), waiting("coding")
        admit_waiting_tasks(at="one pod and two measured places")
        assert seated(short)
        assert seated(coding)
        assert claim_run(coding) == ""
        assert claim_run(short) == ""
        assert SlotSeats.seat_of(f"task:{short.pk}") is None

    def test_a_short_task_with_no_pod_leaves_the_pod_free_for_a_loop(
        self, kit: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        decision_for(monkeypatch)
        short = waiting("short_describe")
        assert pending_lane_denial(short) is None
        assert claim_run(short) == ""
        assert SlotSeats.seat_of(f"task:{short.pk}") is None
        loop = waiting("architectural_review")
        assert pending_lane_denial(loop) is None
        assert claim_run(loop) == ""

    @pytest.mark.parametrize("route", ["manual", "worker"])
    def test_an_occupied_loop_checkout_does_not_hide_runnable_work(
        self, kit: Path, monkeypatch: pytest.MonkeyPatch, route: str
    ) -> None:
        decision_for(monkeypatch)
        loop, coding = waiting("evals", expedited=True), waiting("coding")
        admit_waiting_tasks(at="before another holder")
        assert seated(loop)
        Worktree.objects.create(
            ticket=loop.ticket,
            repo_path="first",
            branch="work",
            occupied_by="another-worker",
            occupancy_expires_at=timezone.now() + timedelta(minutes=10),
        )
        if route == "manual":
            assert Command()._claim_next_task(claimed_by="worker") == coding
        else:
            assert Task.objects.claim_next_pending(claimed_by="worker", ordering=admission_claim_order()) == coding

    def test_work_next_cannot_start_a_loop_during_yield_collapse(
        self, kit: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        decision_for(monkeypatch)
        loop = waiting("evals")
        monkeypatch.setattr(yield_gate, "read_yield_signal", lambda: YieldSignal(completed=2, failed=21))
        assert Command()._claim_next_task(claimed_by="worker") is None
        loop.refresh_from_db()
        assert loop.status == Task.Status.PENDING

    @pytest.mark.parametrize("brake", ["peril", "quota"])
    def test_an_eval_cannot_start_after_a_new_hard_hold(
        self, kit: Path, monkeypatch: pytest.MonkeyPatch, brake: str
    ) -> None:
        row = waiting("evals")
        admit_waiting_tasks(at="ready")
        assert pending_lane_denial(row) is None
        if brake == "peril":
            monkeypatch.setattr(
                measured_runtime,
                "_fresh_state",
                lambda now: {"count": 3, "reason": "peril: memory.available", "peril_at": now},
            )
        else:
            pressure = AdmissionPressure(components=(PressureComponent("quota", 1.0, "halt"),), shed_at=0.9)
            monkeypatch.setattr("teatree.core.agent_admission.pressure_for", lambda **_signals: pressure)
        assert claim_run(row)
        row.refresh_from_db()
        assert row.status == Task.Status.PENDING

    @pytest.mark.parametrize("route", ["manual", "claim"])
    def test_claim_order_agrees_with_the_last_physical_place(
        self, kit: Path, monkeypatch: pytest.MonkeyPatch, route: str
    ) -> None:
        decision_for(monkeypatch, 3)
        rows = [waiting("coding", expedited=True) for _ in range(3)]
        for row, name in zip(rows, ("one", "one", "two"), strict=True):
            Ticket.objects.filter(pk=row.ticket_id).update(requested_by=name)
        admit_waiting_tasks(at="three")
        assert all(seated(row) for row in rows)
        assert SlotSeats.promise("hold:one", lease_seconds=600)
        assert SlotSeats.promise("hold:two", lease_seconds=600)
        if route == "manual":
            claimed = Command()._claim_next_task(claimed_by="worker")
        else:
            claimed = Task.objects.claim_next_pending(claimed_by="worker", ordering=admission_claim_order())
        assert claimed in rows
        assert SlotSeats.seat_of(f"task:{claimed.pk}") is not None

    def test_a_deterministic_task_cannot_retake_a_place_reassigned_after_preflight(
        self, kit: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        decision_for(monkeypatch)
        short = waiting("short_describe")
        admit_waiting_tasks(at="booked")
        assert seated(short)
        assert pending_lane_denial(short) is None
        expedited = waiting("coding", expedited=True)
        admit_waiting_tasks(at="other ticket")
        assert not seated(short)
        assert claim_run(expedited) == ""
        assert claim_run(short)
        short.refresh_from_db()
        assert short.status == Task.Status.PENDING

    @pytest.mark.parametrize("route", ["manual", "claim"])
    def test_a_direct_claim_fills_the_reserved_place_after_contraction(
        self, kit: Path, monkeypatch: pytest.MonkeyPatch, route: str
    ) -> None:
        decision_for(monkeypatch, 5)
        first, second, ordinary = [waiting("coding") for _ in range(3)]
        admit_waiting_tasks(at="wide")
        assert claim_run(first) == claim_run(second) == ""
        assert seated(ordinary)
        decision_for(monkeypatch, 4)
        expedited = waiting("coding", expedited=True)
        if route == "manual":
            assert Command()._claim_next_task(claimed_by="worker") == expedited
        else:
            assert Task.objects.claim_next_pending(claimed_by="worker", ordering=admission_claim_order()) == expedited
        assert not seated(ordinary)

    def test_a_seated_deterministic_phase_cannot_start_after_the_only_place_is_taken(
        self, kit: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        decision_for(monkeypatch, 2)
        tasks(1)
        short = waiting("short_describe")
        Task.objects.filter(pk=short.pk).update(admitted_at=timezone.now())
        assert pending_lane_denial(short) is None
        decision_for(monkeypatch)
        assert Task.objects.claim_next_pending(claimed_by="task-worker", ordering=admission_claim_order()) is None
        short.refresh_from_db()
        assert short.status == Task.Status.PENDING

    def test_the_worker_and_expedited_reservations_never_promise_the_same_place(self, kit: Path) -> None:
        seed(kit, count=4, changed_at=timezone.now().timestamp())
        ordinary = [waiting("coding") for _ in range(3)]
        assert headless_admission_status().capacity.count == 4
        admit_waiting_tasks(at="four measured places")

        assert [seated(row) for row in ordinary] == [True, True, False]
        expedited = waiting("e2e", expedited=True)
        admit_waiting_tasks(at="the expedited place")
        for task in [*ordinary[:2], expedited]:
            assert seated(task)
            assert (
                claim_when_admitted(
                    partial(task.claim, claimed_by="task-worker", lease_seconds=HEARTBEAT_MATCHED_LEASE_SECONDS),
                    task=task,
                )
                == ""
            )
        assert LoopLease.objects.get(name=f"{LEASE_PREFIX}{LARGE_SEAT_NUMBER}1").owner == f"task:{expedited.pk}"

    def test_an_expedited_e2e_run_takes_the_last_place_with_its_large_resources(self, kit: Path) -> None:
        tasks(2)
        assert headless_admission_status().capacity.count == 3
        coding, e2e = waiting("coding"), waiting("e2e", expedited=True)

        admit_waiting_tasks(at="kit")

        assert (seated(e2e), seated(coding)) == (True, False)
        assert (
            claim_when_admitted(
                partial(e2e.claim, claimed_by="task-worker", lease_seconds=HEARTBEAT_MATCHED_LEASE_SECONDS), task=e2e
            )
            == ""
        )
        assert LoopLease.objects.get(name=f"{LEASE_PREFIX}{LARGE_SEAT_NUMBER}1").owner == f"task:{e2e.pk}"

    def test_an_expedited_ticket_run_takes_the_last_place_even_with_large_pods_running(self, kit: Path) -> None:
        tasks(2, phase="e2e")
        expedited, e2e = waiting("coding", expedited=True), waiting("e2e")

        admit_waiting_tasks(at="kit")

        assert (seated(expedited), seated(e2e)) == (True, False)

    @pytest.mark.parametrize("phase", ["coding", "e2e"])
    def test_a_full_pool_defers_even_expedited_runs_until_one_finishes(self, kit: Path, phase: str) -> None:
        running = tasks(3)
        queued, expedited = waiting("coding"), waiting(phase, expedited=True)
        assert headless_admission_status().capacity.count == 3
        admit_waiting_tasks(at="all places taken")
        assert (seated(queued), seated(expedited)) == (False, False)

        Task.objects.filter(pk=running[0].pk).update(status=Task.Status.COMPLETED)
        admit_waiting_tasks(at="one place freed")

        assert (seated(queued), seated(expedited)) == (False, True)

    @pytest.mark.parametrize("phase", ["coding", "e2e"])
    def test_the_expedited_reservation_is_shared_by_both_sizes(self, kit: Path, phase: str) -> None:
        ordinary = [waiting(phase) for _ in range(3)]
        assert headless_admission_status().capacity.count == 3

        admit_waiting_tasks(at="three places")

        assert [seated(row) for row in ordinary] == [True, True, False]
        expedited = waiting("coding", expedited=True)
        admit_waiting_tasks(at="three places")
        assert seated(expedited)


@pytest.mark.django_db(transaction=True)
class TestConcurrentPlaces:
    def test_two_ordinary_bookings_cannot_take_the_expedited_place(self, kit: Path) -> None:
        tasks(1)
        first, second = waiting("coding"), waiting("e2e")
        assert headless_admission_status().capacity.count == 3
        book = partial(record_measured_admission, Task.objects.all(), ceiling=3, places=RunPlaces())

        assert not competing_write(partial(book, first.pk), partial(book, second.pk))
        assert seated(first)
        assert not seated(second)

    def test_a_follow_up_cannot_reuse_a_place_being_taken_by_another_ticket(self, kit: Path) -> None:
        seed(kit, count=1, changed_at=timezone.now().timestamp())
        assert headless_admission_status().capacity.count == 1
        first, second = waiting("coding"), follow_up()
        book = partial(record_measured_admission, Task.objects.all(), first.pk, 1, places=RunPlaces())
        follow = partial(_book, second, timezone.now(), 1, RunPlaces())

        assert not competing_write(book, follow)
        assert seated(first)
        assert not seated(second)

    def test_two_pod_sizes_cannot_lease_the_only_measured_place(self, kit: Path) -> None:
        seed(kit, count=1, changed_at=timezone.now().timestamp())
        assert headless_admission_status().capacity.count == 1
        regular = partial(SlotSeats.promise, "hold:first", lease_seconds=600)
        large = partial(SlotSeats.promise, "hold:second", lease_seconds=600, pool=SeatPool.LARGE)
        assert not competing_write(regular, large)
        assert SlotSeats.seat_of("hold:first") is not None
        assert SlotSeats.seat_of("hold:second") is None
