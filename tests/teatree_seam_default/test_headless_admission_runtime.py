import json
from dataclasses import asdict
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import click
import pytest
import typer
from click.testing import CliRunner
from django.utils import timezone
from typer.testing import CliRunner as TyperRunner

from teatree.cli.doctor.checks_admission_pressure import _check_box_occupancy
from teatree.cli.wip import register_wip_commands
from teatree.cli.worker import worker_app
from teatree.core import agent_admission, task_dispatch
from teatree.core.admission import measured_runtime
from teatree.core.admission.measured_admission import (
    ADMISSION_STEP,
    EMERGENCY_SEAT_CAP,
    MINIMUM_FREE_BYTES,
    Metric,
    Sample,
)
from teatree.core.admission.measured_host import CGROUP_ROOT_SETTING, HOST_PROC_SETTING, LinuxSampler
from teatree.core.admission.measured_runtime import capacity_inputs
from teatree.core.admission_pressure import QuotaSignal
from teatree.core.agent_admission import agent_admission_verdict, headless_admission_status
from teatree.core.checking_remaining import QueueState
from teatree.core.management.commands.tasks import Command
from teatree.core.managers_admission import EXPEDITED_SEAT_FROM
from teatree.core.models import ConfigSetting, Session, Task, TaskAttempt, Ticket
from teatree.loops.agent_queues import agent_executor_queues
from teatree.seam_default import runtime_facet
from teatree.seam_default.credentials import FACTORY_OVERLAY
from tests._control_plane import enter_control_plane
from tests._expedite_kit import expedite_rows
from tests.teatree_core.test_measured_host import proc_tree

pytestmark = [pytest.mark.django_db, pytest.mark.real_measured_admission]


@pytest.fixture
def measured_host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    proc, group = proc_tree(tmp_path)
    (proc / "stat").write_text("cpu  0 0 0 700 0 0 0 300 0 0\n" + "".join(f"cpu{i} 1\n" for i in range(16)))
    (proc / "pressure/cpu").write_text(
        "some avg10=10 avg60=0 avg300=0 total=0\nfull avg10=0 avg60=0 avg300=0 total=0\n"
    )
    monkeypatch.setenv(HOST_PROC_SETTING, str(proc))
    monkeypatch.setenv(CGROUP_ROOT_SETTING, str(group))
    monkeypatch.setenv("T3_DATA_DIR", str(tmp_path))
    enter_control_plane(monkeypatch)
    monkeypatch.setattr("teatree.core.admission.measured_runtime.worktree_root", lambda: tmp_path)
    return tmp_path


def seed(root: Path, *, count: int = 4, changed_at: float | None = None) -> None:
    now = timezone.now().timestamp()

    current, _ = LinuxSampler(root / "proc", root / "group", workspace=root, previous_swap=(0, 0, now - 60)).read(
        now, (0, 0)
    )
    current.metrics["tasks.running"] = Metric(4, "Task.live seats", now, "host")
    rows = []
    for at in range(20):
        when = now - 1200 + at * 60
        metrics = {
            name: Metric(value.value, value.source, when, value.scope) for name, value in current.metrics.items()
        }
        metrics["cpu.busy"] = Metric(0.4, str(root / "proc/stat"), when, "host:boot-one")
        metrics["cpu.some"] = Metric(20, str(root / "proc/pressure/cpu"), when, "host:boot-one")
        rows.append(asdict(Sample(when, metrics)))
    (root / "admission-measurements.json").write_text(
        json.dumps(
            {
                "samples": rows,
                "ticks": [0, 0],
                "swap": [0, 0, now - 60],
                "count": count,
                "changed_at": changed_at or now - 60,
            }
        )
    )


def tasks(count: int, *, phase: str = "coding", status: str = Task.Status.CLAIMED) -> list[Task]:
    tickets = [Ticket.objects.create() for _ in range(count)]
    rows = [
        Task(
            ticket=ticket,
            session=Session.objects.create(ticket=ticket),
            phase=phase,
            status=status,
            lease_expires_at=timezone.now() + timedelta(hours=1) if status == Task.Status.CLAIMED else None,
        )
        for ticket in tickets
    ]
    return Task.objects.bulk_create(rows)


class TestHeadlessAdmissionRuntime:
    def test_shared_measured_count_replaces_class_seats(self, measured_host: Path) -> None:
        seed(measured_host, count=6, changed_at=timezone.now().timestamp())
        tasks(3)
        tasks(1, phase="reviewing")
        status = headless_admission_status()
        assert status.capacity.count == 6
        assert status.occupied.total == 4
        verdict = status.verdict()
        row = tasks(1, phase="shipping", status=Task.Status.PENDING)[0]
        expedite_rows(Ticket.objects.filter(pk=row.ticket_id))
        assert verdict.admit(row.pk, row.phase, at="test")
        assert verdict.denied_reason("coding") is not None
        assert verdict.denied_reason("answering") is not None

    def test_stale_parallel_snapshot_cannot_book_beyond_global_count(self, measured_host: Path) -> None:
        seed(measured_host, count=6, changed_at=timezone.now().timestamp())
        tasks(4)
        first, second = agent_admission_verdict(), agent_admission_verdict()
        review = tasks(1, phase="reviewing", status=Task.Status.PENDING)[0]
        expedite_rows(Ticket.objects.filter(pk=review.ticket_id))
        coding = tasks(1, status=Task.Status.PENDING)[0]
        assert first.admit(review.pk, review.phase, at="test")
        assert not second.admit(coding.pk, coding.phase, at="test")
        assert not first.admit(review.pk, review.phase, at="test")

    def test_a_stored_cap_row_no_longer_bounds_admission(self, measured_host: Path) -> None:
        seed(measured_host)
        ConfigSetting.objects.set_value("overlays", {FACTORY_OVERLAY: {"headless_agent_max_live": 1}})
        tasks(4)
        assert capacity_inputs() == EMERGENCY_SEAT_CAP
        status = headless_admission_status()
        assert status.capacity.bound == EMERGENCY_SEAT_CAP
        assert status.capacity.count == 4 + ADMISSION_STEP

    def test_status_reports_actual_inputs_and_no_seat_is_booked(self, measured_host: Path) -> None:
        seed(measured_host)
        tasks(4)
        status = headless_admission_status()
        payload = status.as_json()
        assert payload["ceiling"] == 4 + ADMISSION_STEP
        assert payload["bound"] == EMERGENCY_SEAT_CAP
        assert payload["inputs"]["cpu.busy"]["value"] == pytest.approx(0.3)
        assert payload["inputs"]["cpu.some"]["danger"] == 100  # the physical limit, never recent history
        assert "source=" in status.line()
        assert "age=" in status.line()
        assert "expedited +200, stage, age" in status.line()
        assert not Task.objects.filter(admitted_at__isnull=False).exists()

    def test_unavailable_metrics_leave_one_nominal_seat_as_a_delivery_path(self, measured_host: Path) -> None:
        (measured_host / "proc/pressure/cpu").unlink()
        ordinary = tasks(1, status=Task.Status.PENDING)[0]
        later = tasks(1, status=Task.Status.PENDING)[0]
        status = headless_admission_status()
        assert status.capacity.count == 1
        assert status.capacity.reason == "metrics-unavailable"
        assert "metrics-unavailable" in status.line()
        verdict = agent_admission_verdict()
        assert verdict.admit(ordinary.pk, ordinary.phase, at="unavailable")  # the one seat, nothing else running
        assert not verdict.admit(later.pk, later.phase, at="unavailable")  # never more than one
        assert len(agent_executor_queues(None)) == 1
        assert len(agent_executor_queues(status.capacity)) == 1

    def test_peril_denies_every_lane_outright(self, measured_host: Path) -> None:
        seed(measured_host, count=4)
        (measured_host / "proc/meminfo").write_text("MemTotal: 65850572 kB\nMemAvailable: 1024 kB\n")  # 1 MiB left
        tasks(4)
        expedited = tasks(1, status=Task.Status.PENDING)[0]
        expedite_rows(Ticket.objects.filter(pk=expedited.ticket_id))
        status = headless_admission_status()
        assert status.capacity.reason == "peril: memory.available"
        assert "peril" in (status.verdict().denied_reason("coding") or "")
        assert not agent_admission_verdict().admit(expedited.pk, expedited.phase, at="peril")

    def test_persisted_ramp_waits_and_survives_a_new_probe(self, measured_host: Path) -> None:
        seed(measured_host)
        tasks(4)
        assert headless_admission_status().capacity.count == 4 + ADMISSION_STEP
        tasks(1, phase="reviewing")
        assert headless_admission_status().capacity.count == 4 + ADMISSION_STEP
        state = json.loads((measured_host / "admission-measurements.json").read_text())
        assert state["count"] == 4 + ADMISSION_STEP

    def test_a_command_that_only_reports_shows_the_recorded_count_and_writes_nothing(self, measured_host: Path) -> None:
        seed(measured_host)
        tasks(4)
        assert headless_admission_status().capacity.count == 4 + ADMISSION_STEP
        state = measured_host / "admission-measurements.json"
        recorded = state.read_bytes()
        overlay_app = typer.Typer()
        register_wip_commands(overlay_app)

        @click.command()
        def doctor() -> None:
            _check_box_occupancy()

        worker = TyperRunner().invoke(worker_app, ["status", "--json"])
        wip = TyperRunner().invoke(overlay_app, ["wip", "show"])
        box = CliRunner().invoke(doctor)
        queue = QueueState.from_tasks([], [], timezone.now())

        assert state.read_bytes() == recorded
        assert json.loads(worker.stdout)["agent_admission"]["ceiling"] == 4 + ADMISSION_STEP
        assert f"measured count {4 + ADMISSION_STEP} " in wip.output
        assert f"measured count {4 + ADMISSION_STEP} " in box.output
        assert queue

    def test_manual_claim_uses_rank_instead_of_creation_order(self, measured_host: Path) -> None:

        seed(measured_host)
        tasks(4)
        ordinary = tasks(1, status=Task.Status.PENDING)[0]
        expedited = tasks(1, status=Task.Status.PENDING)[0]
        expedite_rows(Ticket.objects.filter(pk=expedited.ticket_id))
        claimed = Command()._claim_next_task(claimed_by="test")
        assert claimed.pk == expedited.pk
        ordinary.refresh_from_db()
        assert ordinary.status == Task.Status.PENDING

    def test_recent_task_latency_reaches_the_measured_decision(self, measured_host: Path) -> None:

        seed(measured_host)
        tasks(4)
        completed = tasks(1, status=Task.Status.COMPLETED)[0]
        now = timezone.now()
        for _ in range(20):
            attempt = TaskAttempt.objects.create(task=completed, ended_at=now)
            TaskAttempt.objects.filter(pk=attempt.pk).update(started_at=now - timedelta(seconds=90))
        status = headless_admission_status()
        assert status.capacity.inputs["latency"]["value"] == 90
        assert status.capacity.inputs["completion"]["value"] == 1

    def test_a_denied_head_does_not_hide_a_seated_fitting_row(self, measured_host: Path) -> None:
        seed(measured_host, count=6, changed_at=timezone.now().timestamp())
        tasks(3)
        priority = tasks(1)[0]
        expedite_rows(Ticket.objects.filter(pk=priority.ticket_id))
        # Four active claims and one seated row fill all five task places.
        head = tasks(1, status=Task.Status.PENDING)[0]
        seated = tasks(1, status=Task.Status.PENDING)[0]
        Task.objects.filter(pk=seated.pk).update(admitted_at=timezone.now())
        claimed = Command()._claim_next_task(claimed_by="test")
        assert claimed.pk == seated.pk
        head.refresh_from_db()
        assert head.status == Task.Status.PENDING

    def test_running_claims_keep_their_seats_past_the_pending_window(self, measured_host: Path) -> None:
        seed(measured_host, count=6, changed_at=timezone.now().timestamp())
        claimed = tasks(4)
        Task.objects.filter(pk__in=[row.pk for row in claimed]).update(admitted_at=timezone.now() - timedelta(hours=1))
        row = tasks(1, status=Task.Status.PENDING)[0]
        assert not agent_admission_verdict().admit(row.pk, row.phase, at="test")

    def test_a_lapsed_pending_seat_can_be_rebooked(self, measured_host: Path) -> None:
        seed(measured_host)
        tasks(4)
        row = tasks(1, status=Task.Status.PENDING)[0]
        Task.objects.filter(pk=row.pk).update(admitted_at=timezone.now() - timedelta(hours=1))
        expedite_rows(Ticket.objects.filter(pk=row.ticket_id))
        assert agent_admission_verdict().admit(row.pk, row.phase, at="test")

    def test_unavailable_status_is_strict_json(self, measured_host: Path) -> None:
        (measured_host / "proc/pressure/cpu").unlink()
        payload = headless_admission_status().as_json()
        assert "metrics-unavailable" in json.dumps(payload, allow_nan=False)

    def test_new_boot_requires_a_fresh_cpu_delta(self, measured_host: Path) -> None:
        seed(measured_host)
        (measured_host / "proc/sys/kernel/random/boot_id").write_text("boot-two")
        result = headless_admission_status().capacity
        assert result.reason == "metrics-unavailable"
        assert result.count == 1

    def test_performance_evidence_reports_its_actual_age(
        self, measured_host: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seed(measured_host)
        now = timezone.now()
        monkeypatch.setattr(measured_runtime.time, "time", now.timestamp)
        row = tasks(1, status=Task.Status.COMPLETED)[0]
        attempt = TaskAttempt.objects.create(task=row, ended_at=now - timedelta(seconds=30))
        TaskAttempt.objects.filter(pk=attempt.pk).update(started_at=now - timedelta(seconds=120))
        result = headless_admission_status().capacity
        assert result.inputs["latency"]["value"] == 90
        assert result.inputs["latency"]["age"] == 30

    def test_long_settle_still_collects_a_recent_window(
        self, measured_host: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(measured_runtime, "ADMISSION_SETTLE_SECONDS", 300)
        seed(measured_host)
        now = timezone.now().timestamp()
        monkeypatch.setattr(measured_runtime.time, "time", lambda: now)
        first = json.loads((measured_host / "admission-measurements.json").read_text())
        first["samples"] = first["samples"][-1:]
        (measured_host / "admission-measurements.json").write_text(json.dumps(first))
        headless_admission_status()
        state = json.loads((measured_host / "admission-measurements.json").read_text())
        assert len(state["samples"]) == 2

    def test_quota_pacing_bounds_capacity_without_compounding_the_ramp(
        self, measured_host: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seed(measured_host)
        tasks(4)
        monkeypatch.setattr(runtime_facet, "TOKEN_BRAKES_APPLY", True)
        quota = QuotaSignal(
            fresh=True,
            all_accounts_exhausted=False,
            weekly_utilization=0.7,
            short_utilization=0,
            seconds_to_weekly_reset=302400,
        )
        with patch.object(agent_admission, "read_quota_signal", return_value=quota):
            assert headless_admission_status().capacity.count == 4 + ADMISSION_STEP

    @pytest.mark.parametrize("count", [EXPEDITED_SEAT_FROM, 5, 9])
    def test_last_measured_seat_is_reserved_for_expedited(self, measured_host: Path, count: int) -> None:
        seed(
            measured_host,
            count=count if count == EXPEDITED_SEAT_FROM else count + 1,
            changed_at=timezone.now().timestamp(),
        )
        tasks(count - 1)
        ordinary = tasks(1, status=Task.Status.PENDING)[0]
        expedited = tasks(1, status=Task.Status.PENDING)[0]
        expedite_rows(Ticket.objects.filter(pk=expedited.ticket_id))
        verdict = agent_admission_verdict()
        assert not verdict.admit(ordinary.pk, ordinary.phase, at="reserved seat")
        assert verdict.admit(expedited.pk, expedited.phase, at="reserved seat")

    def test_saturated_cpu_keeps_the_reserved_seat_open_to_expedited_work(self, measured_host: Path) -> None:
        seed(measured_host, count=9, changed_at=timezone.now().timestamp())
        # 99% busy since the last reading: saturation, not peril.
        (measured_host / "proc/stat").write_text(
            "cpu  990 0 0 10 0 0 0 0 0 0\n" + "".join(f"cpu{i} 1\n" for i in range(16))
        )
        tasks(7)
        ordinary = tasks(1, status=Task.Status.PENDING)[0]
        expedited = tasks(1, status=Task.Status.PENDING)[0]
        expedite_rows(Ticket.objects.filter(pk=expedited.ticket_id))
        status = headless_admission_status()
        assert status.capacity.reason == "holding: cpu.busy"
        assert status.capacity.count == 9
        verdict = agent_admission_verdict()
        assert not verdict.admit(ordinary.pk, ordinary.phase, at="saturated")
        assert verdict.admit(expedited.pk, expedited.phase, at="saturated")

    @pytest.mark.parametrize("path", ["manual", "headless"])
    def test_eight_non_expedited_claimed_expedited_gets_next_free_seat(
        self, measured_host: Path, monkeypatch: pytest.MonkeyPatch, path: str
    ) -> None:
        seed(measured_host, count=9, changed_at=timezone.now().timestamp())
        active = tasks(8)
        # Reviews outrank expedited coding in the old additive score.
        ordinary = tasks(1, phase="reviewing", status=Task.Status.PENDING)[0]
        expedited = tasks(1, status=Task.Status.PENDING)[0]
        expedite_rows(Ticket.objects.filter(pk=expedited.ticket_id))
        Task.objects.filter(pk=active[0].pk).update(status=Task.Status.COMPLETED)
        if path == "manual":
            claimed = Command()._claim_next_task(claimed_by="reserved-seat-test")
            assert claimed is not None
            assert claimed.pk == expedited.pk
        else:
            monkeypatch.setattr(Ticket, "has_dispatchable_overlay", lambda _self: True)
            monkeypatch.setattr(task_dispatch, "enqueue_execution", lambda *_args: True)
            assert task_dispatch.admit_waiting_tasks(at="reserved-seat-test") == [expedited.pk]
        ordinary.refresh_from_db()
        assert ordinary.status == Task.Status.PENDING
        assert ordinary.admitted_at is None

    def test_status_measures_and_judges_free_disk_of_the_data_path(self, measured_host: Path) -> None:
        seed(measured_host)
        tasks(4)

        inputs = headless_admission_status().as_json()["inputs"]

        for reading in ("disk.data.available", "disk.data.inodes.available"):
            assert inputs[reading]["value"] > 0
            assert inputs[reading]["danger"] > 0
        assert inputs["disk.data.available"]["danger"] >= MINIMUM_FREE_BYTES

    def test_status_and_doctor_show_reserved_seats_and_holding_metric(self, measured_host: Path) -> None:
        seed(measured_host)
        tasks(4)
        status = headless_admission_status()
        assert status.as_json().get("reserved_seats") == 1
        assert "reserved expedited seats 1" in status.line()
        assert "disk.available=" in status.line()
        assert "swap.in=" in status.line()

        @click.command()
        def check() -> None:
            _check_box_occupancy()

        result = CliRunner().invoke(check)
        assert result.exit_code == 0, result.output
        assert "reserved expedited seats 1" in result.output
        assert "disk.available=" in result.output

    def test_loop_claim_cannot_bypass_the_reserved_seat(self, measured_host: Path) -> None:
        seed(measured_host, count=6, changed_at=timezone.now().timestamp())
        tasks(4)
        ordinary = tasks(1, status=Task.Status.PENDING)[0]
        assert Task.objects.claim_next_pending(claimed_by="loop-reserved-test") is None
        expedited = tasks(1, status=Task.Status.PENDING)[0]
        expedite_rows(Ticket.objects.filter(pk=expedited.ticket_id))
        claimed = Task.objects.claim_next_pending(claimed_by="loop-reserved-test")
        assert claimed is not None
        assert claimed.pk == expedited.pk
        ordinary.refresh_from_db()
        assert ordinary.admitted_at is None

    def test_direct_headless_execution_books_the_reserved_seat(self, measured_host: Path) -> None:
        seed(measured_host, count=6, changed_at=timezone.now().timestamp())
        tasks(4)
        ordinary = tasks(1, status=Task.Status.PENDING)[0]
        assert agent_admission.pending_lane_denial(ordinary) is not None
        expedited = tasks(1, status=Task.Status.PENDING)[0]
        expedite_rows(Ticket.objects.filter(pk=expedited.ticket_id))
        assert agent_admission.pending_lane_denial(expedited) is None
        expedited.refresh_from_db()
        assert expedited.admitted_at is not None

    def test_status_names_the_token_hold_while_host_metrics_have_headroom(
        self, measured_host: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seed(measured_host)
        monkeypatch.setattr(runtime_facet, "TOKEN_BRAKES_APPLY", True)
        quota = QuotaSignal(
            fresh=True,
            all_accounts_exhausted=True,
            weekly_utilization=1,
            short_utilization=1,
            seconds_to_weekly_reset=60,
        )
        monkeypatch.setattr(agent_admission, "read_quota_signal", lambda: quota)
        status = headless_admission_status()
        assert not status.capacity.hold
        assert status.verdict().denied_reason("coding") is not None
        assert status.as_json()["holding"] == status.pressure.reason
