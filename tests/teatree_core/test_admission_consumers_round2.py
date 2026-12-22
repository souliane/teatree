import fcntl
import json
import time
from dataclasses import asdict
from datetime import timedelta
from pathlib import Path
from types import ModuleType

import pytest
import typer
from django.utils import timezone
from typer.testing import CliRunner

from teatree.cli.wip import register_wip_commands
from teatree.config import get_effective_settings
from teatree.config.env_overrides import env_setting_overrides
from teatree.config.known_settings import config_key_hint
from teatree.config.stored_row_health import stored_row_note
from teatree.core import admission_governor
from teatree.core.admission import measured_runtime
from teatree.core.admission.lanes import LaneOccupancy
from teatree.core.admission.measured_admission import Sample
from teatree.core.admission.measured_host import HOST_PROC_SETTING, LinuxSampler
from teatree.core.admission_pressure import AdmissionPressure
from teatree.core.agent_admission import HeadlessAdmissionStatus
from teatree.core.intake import concurrency
from teatree.core.managers_admission import record_measured_admission
from teatree.core.models import ConfigSetting, Task, Ticket
from teatree.core.overlay import OverlayConfig
from teatree.core.telemetry.admission_schema import _safe_admission_reason
from teatree.loop.phases import orchestrate
from teatree.loop.phases.orchestrate import merge_lane_target, write_lane_target
from tests._control_plane import measured_places
from tests._expedite_kit import expedite_rows
from tests.teatree_core.test_measured_admission import sample
from tests.teatree_seam_default.test_headless_admission_runtime import tasks

pytestmark = [pytest.mark.django_db, pytest.mark.real_measured_admission]


@pytest.fixture(autouse=True)
def twenty_slots(monkeypatch: pytest.MonkeyPatch) -> None:
    """A box with twenty slots, so a recorded count is not clamped by an unknown slot count."""
    monkeypatch.setattr(measured_runtime, "capacity_inputs", lambda: 20)


def _peril_state(tmp_path: Path, count: int = 3) -> None:
    now = time.time()
    state = {"count": count, "hold": True, "reason": "peril: disk.available", "decided_at": now, "peril_at": now}
    (tmp_path / "admission-measurements.json").write_text(json.dumps({**state, "samples": []}))


def _quota() -> admission_governor.QuotaSignal:
    return admission_governor.QuotaSignal(
        fresh=False,
        all_accounts_exhausted=False,
        weekly_utilization=0,
        short_utilization=0,
        seconds_to_weekly_reset=None,
    )


class TestAdmissionConsumersRound2:
    @pytest.mark.parametrize(
        "key",
        [
            "write_wip",
            "merge_wip",
            "boost_concurrency",
            "issue_implementer_max_concurrent",
            "intake_ram_per_agent_gb",
            "intake_ram_reserve_gb",
            "max_concurrent_auto_starts",
        ],
    )
    def test_retired_cap_is_reported_and_cannot_change_measured_count(
        self, key: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setenv("T3_DATA_DIR", str(tmp_path))
        (tmp_path / "admission-measurements.json").write_text(
            json.dumps({"count": 7, "hold": False, "decided_at": time.time(), "samples": [asdict(sample(time.time()))]})
        )
        assert measured_runtime.recorded_count() == 7
        ConfigSetting.objects.create(key=key, value=1)
        monkeypatch.setenv(f"T3_{key.upper()}", "2")

        if key == "max_concurrent_auto_starts":
            config = OverlayConfig(**{key: 1})
            assert key not in OverlayConfig.model_fields
            assert not hasattr(config, key)
            module = ModuleType("legacy_overlay_settings")
            setattr(module, key.upper(), 3)
            monkeypatch.setattr("teatree.core.overlay.import_module", lambda _name: module)
            config = OverlayConfig(settings_module=module.__name__)
            assert not hasattr(config, key)
            ConfigSetting.objects.set_value("overlays", {"legacy": {key: 2}})
            config.apply_toml_overrides("legacy")
            assert not hasattr(config, key)
            assert f"Ignoring {key}: retired: measured admission sizes all work" in caplog.text

        assert config_key_hint(key) == "retired: measured admission sizes all work"
        assert "unknown" in stored_row_note(key)
        assert key not in env_setting_overrides()
        settings = get_effective_settings()
        assert not hasattr(settings, key)
        assert concurrency.resolve_intake_concurrency() == concurrency.INTAKE_TICKET_BUDGET
        assert write_lane_target() == 7
        assert merge_lane_target() == 7
        assert measured_runtime.recorded_count() == 7

    @pytest.mark.parametrize("measured", [0, 1, 19])
    def test_the_intake_budget_does_not_follow_the_measured_count(
        self, monkeypatch: pytest.MonkeyPatch, measured: int
    ) -> None:
        monkeypatch.setattr(measured_runtime, "recorded_count", lambda: measured)
        assert concurrency.resolve_intake_concurrency() == concurrency.INTAKE_TICKET_BUDGET

    def test_write_lane_uses_the_measured_count(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(measured_runtime, "recorded_count", lambda: 19)
        assert write_lane_target() == 19

    def test_resume_is_not_bounded_by_cores_or_old_load_watermarks(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(admission_governor, "recorded_count", lambda: 19)
        machine = admission_governor.MachineSignal(cores=16, load1=40, ram_available_gb=50)
        assert admission_governor.resume_agent_ceiling(machine) == 19

    @pytest.mark.parametrize("problem", ["stale", "missing"])
    def test_recorded_count_gives_consumers_one_nominal_seat_when_evidence_is_unavailable(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, problem: str
    ) -> None:
        monkeypatch.setenv("T3_DATA_DIR", str(tmp_path))
        now = time.time()
        state = {"count": 19, "hold": False, "decided_at": now - 121, "samples": [asdict(sample(now - 121))]}
        if problem != "missing":
            (tmp_path / "admission-measurements.json").write_text(json.dumps(state))
        assert measured_runtime.recorded_count() == 1

    def test_a_held_count_reaches_every_consumer_so_the_expedited_seat_survives_saturation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Saturated: the decision holds at 9. Reading zero here would stop every dispatch on a busy box.
        monkeypatch.setenv("T3_DATA_DIR", str(tmp_path))
        state = {"count": 9, "hold": True, "decided_at": time.time(), "samples": [asdict(sample(time.time()))]}
        (tmp_path / "admission-measurements.json").write_text(json.dumps(state))
        assert measured_runtime.recorded_count() == 9

    def test_legacy_static_dispatch_bound_and_load_cannot_override_measured_count(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(admission_governor, "recorded_count", lambda: 19)
        result = admission_governor.decide_admission(
            quota=admission_governor.QuotaSignal(
                fresh=False,
                all_accounts_exhausted=False,
                weekly_utilization=0,
                short_utilization=0,
                seconds_to_weekly_reset=None,
            ),
            machine=admission_governor.MachineSignal(cores=16, load1=40, ram_available_gb=50),
        )
        assert result.admit
        assert result.ceiling == 19

    def test_shipping_preparation_has_no_one_agent_merge_lane_cap(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(measured_runtime, "recorded_count", lambda: 19)
        assert merge_lane_target() == 19

    def test_wip_show_reports_measured_admission_instead_of_old_widths(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("T3_DATA_DIR", str(tmp_path))
        app = typer.Typer()
        register_wip_commands(app)
        result = CliRunner().invoke(app, ["wip", "show"])
        assert result.exit_code == 0, result.output
        assert "agent admission: measured count" in result.output
        assert "reserved expedited seats" in result.output

    def test_orchestration_plan_cannot_double_the_measured_count_across_phases(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("T3_DATA_DIR", str(tmp_path))
        now = time.time()
        state = tmp_path / "admission-measurements.json"
        state.write_text(json.dumps({"count": 3, "decided_at": now, "changed_at": now}))

        def healthy_sample(_sampler: LinuxSampler, at: float, ticks: tuple[int, int] | None) -> tuple[Sample, None]:
            return sample(at), None

        monkeypatch.setattr(LinuxSampler, "read", healthy_sample)
        tasks(1, phase="coding", status=Task.Status.CLAIMED)
        tasks(4, phase="coding", status=Task.Status.PENDING)
        tasks(4, phase="shipping", status=Task.Status.PENDING)
        expedited = tasks(1, phase="coding", status=Task.Status.PENDING)[0]
        expedite_rows(Ticket.objects.filter(pk=expedited.ticket_id))

        manifest = orchestrate.orchestrate_phase(claim=False)

        measured = json.loads(state.read_text())
        assert measured["inputs"]["memory.available"]["value"] == sample().metrics["memory.available"].value
        assert measured["count"] == manifest.target == 3
        assert len(manifest.entries) == manifest.target - 1
        assert {entry.phase for entry in manifest.entries} == {"coding", "shipping"}

    def test_peril_refuses_new_dispatch_although_the_count_still_covers_the_running_tasks(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Eight running, peril on disk: the decision keeps 7 seats for the running work and must start nothing new.
        monkeypatch.setenv("T3_DATA_DIR", str(tmp_path))
        state = {
            "count": 7,
            "hold": True,
            "reason": "peril: disk.available",
            "decided_at": time.time(),
            "samples": [asdict(sample(time.time()))],
        }
        (tmp_path / "admission-measurements.json").write_text(json.dumps(state))
        assert measured_runtime.recorded_count() == 7
        assert measured_runtime.recorded_peril() == "peril: disk.available"
        result = admission_governor.decide_admission(
            quota=admission_governor.QuotaSignal(
                fresh=False,
                all_accounts_exhausted=False,
                weekly_utilization=0,
                short_utilization=0,
                seconds_to_weekly_reset=None,
            ),
            machine=admission_governor.MachineSignal(cores=16, load1=1, ram_available_gb=50),
        )
        assert not result.admit
        assert result.cause == "measured-host"
        saturated = {**state, "reason": "holding: cpu.busy"}
        (tmp_path / "admission-measurements.json").write_text(json.dumps(saturated))
        assert measured_runtime.recorded_peril() is None

    @pytest.mark.parametrize(
        ("reason", "exported"),
        [
            ("peril: disk.available", "peril: disk.available"),
            ("holding: cpu.busy, cgroup.io.some", "holding: cpu.busy, cgroup.io.some"),
            (
                "measured occupancy 9 at/over bound 9; holding: cpu.some",
                "measured occupancy 9 at/over bound 9; holding: cpu.some",
            ),
            ("peril: customer.alice.account123", "unknown"),
            ("holding: cpu.busy, secret.token", "unknown"),
        ],
    )
    def test_only_the_controllers_own_metric_names_leave_the_process(self, reason: str, exported: str) -> None:
        assert _safe_admission_reason(reason) == exported

    def test_a_reader_that_loses_the_lock_race_keeps_the_fresh_peril_another_reader_recorded(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("T3_DATA_DIR", str(tmp_path))
        monkeypatch.setattr(measured_runtime, "capacity_inputs", lambda: 12)
        state = {
            "count": 0,
            "hold": True,
            "reason": "peril: disk.available",
            "decided_at": time.time(),
            "samples": [asdict(sample(time.time()))],
        }
        (tmp_path / "admission-measurements.json").write_text(json.dumps(state))
        with (tmp_path / "admission-measurements.lock").open("a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)  # another process is measuring right now
            decision = measured_runtime.read_capacity.__wrapped__(8)
        assert decision.reason == "peril: disk.available"
        assert decision.count == 0
        assert decision.hold

    def test_a_reader_that_loses_the_lock_race_without_a_fresh_decision_keeps_one_nominal_seat(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("T3_DATA_DIR", str(tmp_path))
        monkeypatch.setattr(measured_runtime, "capacity_inputs", lambda: 12)
        with (tmp_path / "admission-measurements.lock").open("a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            decision = measured_runtime.read_capacity.__wrapped__(8)
        assert decision.reason == "metrics-unavailable"
        assert decision.count == 1

    def test_a_failed_state_write_keeps_the_computed_decision(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        computed = measured_runtime.Decision(0, "peril: disk.available", 12, hold=True, inputs={})
        monkeypatch.setattr(measured_runtime, "decide", lambda *_args, **_kwargs: computed)
        monkeypatch.setattr(measured_runtime, "_task_evidence", lambda _now: {})

        def refuse(*_args: object, **_kwargs: object) -> int:
            raise OSError

        monkeypatch.setattr(Path, "write_text", refuse)
        assert measured_runtime._read_locked(tmp_path, time.time(), 8, 12) is computed

    def test_a_fresh_peril_counts_although_the_thinned_history_holds_only_an_incomplete_first_sample(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # At start the first sample has no CPU or swap deltas; the peril decided seconds later is not appended.
        monkeypatch.setenv("T3_DATA_DIR", str(tmp_path))
        first = sample(time.time() - 30)
        first.metrics.pop("cpu.busy")
        state = {
            "count": 0,
            "hold": True,
            "reason": "peril: memory.available",
            "decided_at": time.time(),
            "samples": [asdict(first)],
        }
        (tmp_path / "admission-measurements.json").write_text(json.dumps(state))
        assert measured_runtime.recorded_peril() == "peril: memory.available"
        assert measured_runtime.recorded_count() == 0

    def test_an_incomplete_reading_after_a_peril_keeps_the_peril(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        now = time.time()
        unavailable = measured_runtime.Decision(1, "metrics-unavailable", 12, hold=True, inputs={})
        state = {"count": 3, "reason": "peril: disk.available", "peril_at": now - 60}
        kept = measured_runtime._unrecovered_peril(state, unavailable, now, running=5)
        assert kept is not None
        assert (kept.reason, kept.count, kept.hold) == ("peril: disk.available", 3, True)
        # After a whole window without a complete reading the nominal seat comes back.
        assert (
            measured_runtime._unrecovered_peril({**state, "peril_at": now - 1201}, unavailable, now, running=5) is None
        )
        # A complete reading decides on its own.
        healthy = measured_runtime.Decision(6, "headroom", 12, hold=False, inputs={})
        assert measured_runtime._unrecovered_peril(state, healthy, now, running=5) is None

    @pytest.mark.parametrize(("slots", "expected"), [(4, 9), (0, 0), (None, 9)])
    def test_recorded_count_is_clamped_to_the_current_bound(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, slots: int | None, expected: int
    ) -> None:
        monkeypatch.setenv("T3_DATA_DIR", str(tmp_path))
        monkeypatch.setattr(measured_runtime, "capacity_inputs", lambda: slots)
        state = {"count": 9, "hold": False, "decided_at": time.time(), "samples": []}
        (tmp_path / "admission-measurements.json").write_text(json.dumps(state))
        assert measured_runtime.recorded_count() == expected
        (tmp_path / "admission-measurements.json").unlink()
        assert measured_runtime.recorded_count() == min(1, expected)  # the nominal seat obeys the bound too

    def test_a_failed_reading_through_the_runtime_does_not_overwrite_a_recent_peril(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        now = time.time()
        monkeypatch.setenv(HOST_PROC_SETTING, str(tmp_path / "no-proc"))  # every host read fails: metrics-unavailable
        monkeypatch.setattr(measured_runtime, "worktree_root", lambda: tmp_path)
        monkeypatch.setattr(measured_runtime, "_task_evidence", lambda _now: {})
        state = {
            "count": 3,
            "hold": True,
            "reason": "peril: disk.available",
            "decided_at": now - 60,
            "peril_at": now - 60,
            "samples": [],
        }
        (tmp_path / "admission-measurements.json").write_text(json.dumps(state))
        decision = measured_runtime._read_locked(tmp_path, now, 5, 12)
        assert (decision.reason, decision.count, decision.hold) == ("peril: disk.available", 3, True)
        assert json.loads((tmp_path / "admission-measurements.json").read_text())["reason"] == "peril: disk.available"

    @pytest.mark.parametrize("slots", [12, None])
    def test_a_retained_peril_stays_visible_to_every_persisted_reader(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, slots: int | None
    ) -> None:
        # Peril measured 121 s ago (past the 120 s metric age); now a reading without host metrics or without slots.
        now = time.time()
        monkeypatch.setenv("T3_DATA_DIR", str(tmp_path))
        monkeypatch.setenv(HOST_PROC_SETTING, str(tmp_path / ("no-proc" if slots else "proc-unused")))
        monkeypatch.setattr(measured_runtime, "worktree_root", lambda: tmp_path)
        monkeypatch.setattr(measured_runtime, "_task_evidence", lambda _now: {})
        state = {
            "count": 0,
            "hold": True,
            "reason": "peril: memory.available",
            "decided_at": now - 121,
            "peril_at": now - 121,
            "samples": [],
        }
        (tmp_path / "admission-measurements.json").write_text(json.dumps(state))
        decision = measured_runtime._read_locked(tmp_path, now, 0, slots)
        assert decision.reason == "peril: memory.available"
        assert measured_runtime.recorded_peril() == "peril: memory.available"
        assert measured_runtime.recorded_count() == 0
        held = admission_governor.decide_admission(
            quota=admission_governor.QuotaSignal(
                fresh=False,
                all_accounts_exhausted=False,
                weekly_utilization=0,
                short_utilization=0,
                seconds_to_weekly_reset=None,
            ),
            machine=admission_governor.MachineSignal(cores=16, load1=1, ram_available_gb=50),
        )
        assert not held.admit

    def test_a_peril_stays_in_force_for_persisted_readers_when_its_refresh_cannot_be_written(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Disk full: the peril was measured 121 s ago and no later write succeeded.
        now = time.time()
        monkeypatch.setenv("T3_DATA_DIR", str(tmp_path))
        state = {
            "count": 0,
            "hold": True,
            "reason": "peril: disk.available",
            "decided_at": now - 121,
            "peril_at": now - 121,
            "samples": [],
        }
        (tmp_path / "admission-measurements.json").write_text(json.dumps(state))
        assert measured_runtime.recorded_peril() == "peril: disk.available"
        assert measured_runtime.recorded_count() == 0
        # One window after it was measured, with no complete reading since, the nominal seat comes back.
        expired = {**state, "decided_at": now - 1201, "peril_at": now - 1201}
        (tmp_path / "admission-measurements.json").write_text(json.dumps(expired))
        assert measured_runtime.recorded_peril() is None
        assert measured_runtime.recorded_count() == 1

    def test_a_failing_slot_probe_cannot_turn_a_recorded_peril_into_an_admit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("T3_DATA_DIR", str(tmp_path))
        _peril_state(tmp_path)

        def unreadable() -> int | None:
            raise OSError

        monkeypatch.setattr(measured_runtime, "capacity_inputs", unreadable)
        machine = admission_governor.MachineSignal(cores=16, load1=1, ram_available_gb=50)
        assert not admission_governor.decide_admission(quota=_quota(), machine=machine).admit
        assert measured_runtime.recorded_count() == 1  # an unreadable probe bounds to the nominal seat

    def test_nothing_resumes_in_peril(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("T3_DATA_DIR", str(tmp_path))
        _peril_state(tmp_path, count=3)
        machine = admission_governor.MachineSignal(cores=16, load1=1, ram_available_gb=50)
        assert admission_governor.resume_agent_ceiling(machine) == 0

    def test_a_booking_rechecks_peril_and_the_current_bound(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("T3_DATA_DIR", str(tmp_path))
        pending = tasks(1, status=Task.Status.PENDING)[0]
        _peril_state(tmp_path, count=4)  # recorded after the caller's healthy verdict of 4
        assert not record_measured_admission(Task.objects.all(), pending.pk, 4)
        (tmp_path / "admission-measurements.json").unlink()
        tasks(1)  # one seat already taken
        monkeypatch.setattr(measured_runtime, "capacity_inputs", lambda: 1)  # slots shrank to one
        assert not record_measured_admission(Task.objects.all(), pending.pk, 4)
        monkeypatch.setattr(measured_runtime, "capacity_inputs", lambda: 4)
        healthy = {"count": 4, "hold": False, "reason": "headroom", "decided_at": time.time(), "samples": []}
        (tmp_path / "admission-measurements.json").write_text(json.dumps(healthy))
        assert record_measured_admission(Task.objects.all(), pending.pk, 4)

    def test_a_peril_whose_state_could_not_be_written_still_refuses_in_this_process(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("T3_DATA_DIR", str(tmp_path))
        computed = measured_runtime.Decision(0, "peril: disk.available", 12, hold=True, inputs={})
        monkeypatch.setattr(measured_runtime, "decide", lambda *_args, **_kwargs: computed)
        monkeypatch.setattr(measured_runtime, "_task_evidence", lambda _now: {})
        monkeypatch.setattr(measured_runtime, "_write_state", lambda *_args: None)  # the write failed
        measured_runtime._read_locked(tmp_path, time.time(), 8, 12)
        assert measured_runtime.recorded_peril() == "peril: disk.available"
        assert not admission_governor.decide_admission(
            quota=_quota(), machine=admission_governor.MachineSignal(cores=16, load1=1, ram_available_gb=50)
        ).admit

    def test_a_recorded_peril_refuses_before_any_budget_probe_runs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("T3_DATA_DIR", str(tmp_path))
        _peril_state(tmp_path)

        def probe_fails(*_args: object) -> object:
            raise OSError

        monkeypatch.setattr(admission_governor, "budget_capacity", probe_fails)
        decision = admission_governor.decide_admission(
            quota=_quota(), machine=admission_governor.MachineSignal(cores=16, load1=1, ram_available_gb=50)
        )
        assert not decision.admit
        assert decision.cause == "measured-host"

    def test_a_container_without_slots_reads_the_workers_decision_and_never_writes_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The admin container (no agent slots, its own 0.5 GiB cgroup) runs status reads against the shared state.
        now = time.time()
        monkeypatch.setenv("T3_DATA_DIR", str(tmp_path))
        state = {"count": 5, "hold": False, "reason": "headroom", "decided_at": now, "samples": [], "inputs": {}}
        path = tmp_path / "admission-measurements.json"
        path.write_text(json.dumps(state))
        before = path.read_text()
        decision = measured_runtime._read_locked(tmp_path, now, 0, None)
        assert path.read_text() == before
        assert decision.reason == "headroom"
        assert decision.count == 5  # the worker's count: this container has no slots of its own to bound it with

    def test_a_refreshed_peril_still_ends_one_window_after_its_measurement(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Measured at t=0, refreshed by an incomplete reading at t=1199, read at t=1300.
        now = time.time()
        monkeypatch.setenv("T3_DATA_DIR", str(tmp_path))
        state = {
            "count": 0,
            "hold": True,
            "reason": "peril: disk.available",
            "decided_at": now - 101,
            "peril_at": now - 1300,
            "samples": [],
        }
        (tmp_path / "admission-measurements.json").write_text(json.dumps(state))
        assert measured_runtime.recorded_peril() is None
        assert measured_runtime.recorded_count() == 1

    def test_a_peril_refusal_carries_the_measured_inputs(self) -> None:
        inputs = {
            "disk.available": {"value": 2.8e9, "source": "os.statvfs(/w)", "age": 3.0, "scope": "v", "danger": 1.4e10}
        }
        capacity = measured_runtime.Decision(4, "peril: disk.available", 12, hold=True, inputs=inputs)
        status = HeadlessAdmissionStatus(
            capacity=capacity, pressure=AdmissionPressure(components=()), occupied=LaneOccupancy(1, 0, 0)
        )
        reason = status.verdict().denied_reason("coding") or ""
        assert reason.startswith("peril: disk.available")
        assert "os.statvfs(/w)" in reason
        assert "danger" in reason

    def test_a_process_that_knows_a_peril_refuses_on_lock_contention_over_an_older_healthy_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("T3_DATA_DIR", str(tmp_path))
        monkeypatch.setattr(measured_runtime, "capacity_inputs", lambda: 12)
        healthy = {"count": 4, "hold": False, "reason": "headroom", "decided_at": time.time(), "samples": []}
        (tmp_path / "admission-measurements.json").write_text(json.dumps(healthy))
        monkeypatch.setitem(measured_runtime._PROCESS_PERIL, "last", ("peril: disk.available", time.time(), {}))
        with (tmp_path / "admission-measurements.lock").open("a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            decision = measured_runtime.read_capacity.__wrapped__(3)
        assert (decision.reason, decision.hold) == ("peril: disk.available", True)
        assert decision.count == 3  # covers the running tasks, nothing new

    def test_a_retained_peril_keeps_the_measurements_it_was_found_with(self) -> None:
        now = time.time()
        found = {
            "disk.available": {"value": 2.8e9, "source": "os.statvfs(/w)", "age": 0.0, "scope": "v", "danger": 1.4e10}
        }
        state = {"count": 2, "reason": "peril: disk.available", "peril_at": now - 60, "inputs": found}
        unavailable = measured_runtime.Decision(1, "metrics-unavailable", 12, hold=True, inputs={"cpu.busy": {}})
        kept = measured_runtime._unrecovered_peril(state, unavailable, now, running=2)
        assert kept is not None
        assert kept.inputs["disk.available"]["danger"] == pytest.approx(1.4e10)

    @pytest.mark.parametrize(("count", "reserved"), [(0, 0), (1, 0), (2, 0), (3, 1), (9, 1)])
    def test_status_reports_the_reserved_seat_exactly_as_the_booking_reserves_it(
        self, count: int, reserved: int
    ) -> None:
        capacity = measured_runtime.Decision(count, "headroom", 12, hold=False, inputs={})
        status = HeadlessAdmissionStatus(
            capacity=capacity, pressure=AdmissionPressure(components=()), occupied=LaneOccupancy(0, 0, 0)
        )
        assert status.as_json()["reserved_seats"] == reserved

    def test_on_lock_contention_a_known_peril_keeps_its_persisted_evidence(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        now = time.time()
        monkeypatch.setenv("T3_DATA_DIR", str(tmp_path))
        monkeypatch.setattr(measured_runtime, "capacity_inputs", lambda: 12)
        found = {
            "disk.available": {"value": 2.8e9, "source": "os.statvfs(/w)", "age": 0.0, "scope": "v", "danger": 1.4e10}
        }
        state = {"count": 3, "hold": True, "reason": "peril: disk.available", "decided_at": now, "peril_at": now}
        (tmp_path / "admission-measurements.json").write_text(json.dumps({**state, "inputs": found, "samples": []}))
        monkeypatch.setitem(measured_runtime._PROCESS_PERIL, "last", ("peril: disk.available", now, {}))
        with (tmp_path / "admission-measurements.lock").open("a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            decision = measured_runtime.read_capacity.__wrapped__(3)
        assert decision.inputs["disk.available"]["danger"] == pytest.approx(1.4e10)

    def test_persisted_inputs_report_their_real_age_and_malformed_state_is_not_trusted(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        now = time.time()
        monkeypatch.setenv("T3_DATA_DIR", str(tmp_path))
        row = {"value": 2.8e9, "source": "os.statvfs(/w)", "age": 0.0, "scope": "v", "danger": 1.4e10}
        state = {
            "count": 3,
            "hold": False,
            "reason": "headroom",
            "decided_at": now - 60,
            "inputs": {"disk.available": row},
        }
        (tmp_path / "admission-measurements.json").write_text(json.dumps(state))
        decision = measured_runtime._persisted_decision(now, 12)
        assert decision is not None
        assert decision.inputs["disk.available"]["age"] == pytest.approx(60, abs=1)
        for broken in ({**state, "count": "lots"}, {**state, "count": -2}, {**state, "reason": None}):
            (tmp_path / "admission-measurements.json").write_text(json.dumps(broken))
            assert measured_runtime._persisted_decision(now, 12) is None

    def test_a_refreshed_retained_peril_keeps_the_true_age_of_its_evidence(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Peril measured 60 s ago with evidence aged 0; an incomplete reading now refreshes the decision.
        now = time.time()
        monkeypatch.setenv("T3_DATA_DIR", str(tmp_path))
        monkeypatch.setenv(HOST_PROC_SETTING, str(tmp_path / "no-proc"))
        monkeypatch.setattr(measured_runtime, "worktree_root", lambda: tmp_path)
        monkeypatch.setattr(measured_runtime, "_task_evidence", lambda _now: {})
        found = {
            "disk.available": {"value": 2.8e9, "source": "os.statvfs(/w)", "age": 0.0, "scope": "v", "danger": 1.4e10}
        }
        state = {
            "count": 2,
            "hold": True,
            "reason": "peril: disk.available",
            "decided_at": now - 60,
            "peril_at": now - 60,
            "inputs": found,
            "samples": [],
        }
        (tmp_path / "admission-measurements.json").write_text(json.dumps(state))
        measured_runtime._read_locked(tmp_path, now, 2, 12)
        later = measured_runtime._persisted_decision(now + 1, 12)
        assert later is not None
        assert later.inputs["disk.available"]["age"] == pytest.approx(61, abs=1)

    def test_an_unwritten_peril_keeps_its_own_evidence_on_lock_contention(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The peril write failed (the file still holds an older healthy decision); then the lock is contended.
        now = time.time()
        monkeypatch.setenv("T3_DATA_DIR", str(tmp_path))
        monkeypatch.setattr(measured_runtime, "capacity_inputs", lambda: 12)
        healthy = {"count": 4, "hold": False, "reason": "headroom", "decided_at": now - 30, "samples": [], "inputs": {}}
        (tmp_path / "admission-measurements.json").write_text(json.dumps(healthy))
        found = {"disk.available": {"value": 0, "source": "os.statvfs(/w)", "age": 0.0, "scope": "v", "danger": 1.4e10}}
        monkeypatch.setitem(measured_runtime._PROCESS_PERIL, "last", ("peril: disk.available", now - 5, found))
        with (tmp_path / "admission-measurements.lock").open("a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            decision = measured_runtime.read_capacity.__wrapped__(3)
        assert decision.reason == "peril: disk.available"
        assert decision.inputs["disk.available"]["danger"] == pytest.approx(1.4e10)
        assert decision.inputs["disk.available"]["age"] == pytest.approx(5, abs=1)

    def test_interactive_dispatch_refuses_a_recorded_peril_before_a_failing_quota_probe(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from teatree.core import dispatch_admission

        monkeypatch.setenv("T3_DATA_DIR", str(tmp_path))
        _peril_state(tmp_path)

        def quota_unreadable() -> object:
            raise RuntimeError

        monkeypatch.setattr(dispatch_admission, "read_quota_signal", quota_unreadable)
        assert dispatch_admission.dispatch_admission_denied_reason(session_id="s") == "peril: disk.available"

    def test_a_booking_never_uses_an_older_larger_verdict_than_the_latest_count(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("T3_DATA_DIR", str(tmp_path))
        tasks(2)  # two seats taken
        pending = tasks(1, status=Task.Status.PENDING)[0]
        latest = {"count": 1, "hold": True, "reason": "metrics-unavailable", "decided_at": time.time(), "samples": []}
        (tmp_path / "admission-measurements.json").write_text(json.dumps(latest))
        assert not record_measured_admission(Task.objects.all(), pending.pk, 5)

    def test_on_contention_the_newer_unwritten_measurement_beats_an_older_persisted_peril(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        now = time.time()
        monkeypatch.setenv("T3_DATA_DIR", str(tmp_path))
        monkeypatch.setattr(measured_runtime, "capacity_inputs", lambda: 12)
        older = {
            "disk.available": {"value": 2.8e9, "source": "os.statvfs(/w)", "age": 0.0, "scope": "v", "danger": 1.4e10}
        }
        state = {
            "count": 3,
            "hold": True,
            "reason": "peril: disk.available",
            "decided_at": now - 60,
            "peril_at": now - 60,
        }
        (tmp_path / "admission-measurements.json").write_text(json.dumps({**state, "inputs": older, "samples": []}))
        newer = {"disk.available": {"value": 0, "source": "os.statvfs(/w)", "age": 0.0, "scope": "v", "danger": 1.4e10}}
        monkeypatch.setitem(measured_runtime._PROCESS_PERIL, "last", ("peril: disk.available", now - 5, newer))
        with (tmp_path / "admission-measurements.lock").open("a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            decision = measured_runtime.read_capacity.__wrapped__(3)
        assert decision.inputs["disk.available"]["value"] == 0
        assert decision.inputs["disk.available"]["age"] == pytest.approx(5, abs=1)

    def test_an_orchestration_plan_skips_a_refused_head_row_for_a_lower_fitting_one(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        measured_places(monkeypatch, 1)
        head, fitting = tasks(2, phase="coding", status=Task.Status.PENDING)
        Task.objects.filter(pk=fitting.pk).update(admitted_at=timezone.now())  # already seated

        class Verdict:
            @staticmethod
            def claim_denied_reason(_phase: str, *, seated: bool, **_row: int) -> str | None:
                return None if seated else "no seat for an unseated row"

        monkeypatch.setattr(orchestrate, "_plan_verdict", Verdict)
        manifest = orchestrate.orchestrate_phase(claim=False)
        assert [entry.task_id for entry in manifest.entries] == [fitting.pk]
        assert head.pk not in [entry.task_id for entry in manifest.entries]

    def test_an_incomplete_reading_keeps_this_processs_own_unwritten_peril(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        now = time.time()
        monkeypatch.setenv("T3_DATA_DIR", str(tmp_path))
        monkeypatch.setenv(HOST_PROC_SETTING, str(tmp_path / "no-proc"))
        monkeypatch.setattr(measured_runtime, "worktree_root", lambda: tmp_path)
        monkeypatch.setattr(measured_runtime, "_task_evidence", lambda _now: {})
        healthy = {"count": 4, "hold": False, "reason": "headroom", "decided_at": now - 30, "samples": []}
        (tmp_path / "admission-measurements.json").write_text(json.dumps(healthy))
        found = {"disk.available": {"value": 0, "source": "os.statvfs(/w)", "age": 0.0, "scope": "v", "danger": 1.4e10}}
        monkeypatch.setitem(measured_runtime._PROCESS_PERIL, "last", ("peril: disk.available", now - 10, found))
        decision = measured_runtime._read_locked(tmp_path, now, 3, 12)
        assert (decision.reason, decision.hold) == ("peril: disk.available", True)
        assert decision.count <= 3

    def test_on_contention_evidence_is_chosen_by_measurement_time_not_by_a_refreshed_decision(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        now = time.time()
        monkeypatch.setenv("T3_DATA_DIR", str(tmp_path))
        monkeypatch.setattr(measured_runtime, "capacity_inputs", lambda: 12)
        older = {
            "disk.available": {"value": 2.8e9, "source": "os.statvfs(/w)", "age": 0.0, "scope": "v", "danger": 1.4e10}
        }
        # Measured 65 s ago, decision refreshed 5 s ago by an incomplete reading in another process.
        state = {
            "count": 3,
            "hold": True,
            "reason": "peril: disk.available",
            "decided_at": now - 5,
            "peril_at": now - 65,
        }
        (tmp_path / "admission-measurements.json").write_text(json.dumps({**state, "inputs": older, "samples": []}))
        newer = {"disk.available": {"value": 0, "source": "os.statvfs(/w)", "age": 0.0, "scope": "v", "danger": 1.4e10}}
        monkeypatch.setitem(measured_runtime._PROCESS_PERIL, "last", ("peril: disk.available", now - 10, newer))
        with (tmp_path / "admission-measurements.lock").open("a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            decision = measured_runtime.read_capacity.__wrapped__(3)
        assert decision.inputs["disk.available"]["value"] == 0

    @pytest.mark.parametrize("mode", ["plan", "claim"])
    def test_a_waiting_expedited_coding_task_gets_the_one_seat_before_ordinary_shipping(
        self, monkeypatch: pytest.MonkeyPatch, mode: str
    ) -> None:
        measured_places(monkeypatch, 1)
        monkeypatch.setattr(orchestrate, "_plan_verdict", lambda: None)
        tasks(1, phase="shipping", status=Task.Status.PENDING)
        expedited = tasks(1, phase="coding", status=Task.Status.PENDING)[0]
        expedite_rows(Ticket.objects.filter(pk=expedited.ticket_id))
        manifest = orchestrate.orchestrate_phase(claim=mode == "claim")
        assert [entry.task_id for entry in manifest.entries][:1] == [expedited.pk]

    @pytest.mark.parametrize("mode", ["plan", "claim"])
    def test_every_fitting_expedited_task_goes_before_any_ordinary_one_across_lanes(
        self, monkeypatch: pytest.MonkeyPatch, mode: str
    ) -> None:
        # Two seats; expedited shipping, ordinary shipping and expedited coding wait (review reproduction 2).
        measured_places(monkeypatch, 2)
        two_seats = measured_runtime.Decision(2, "headroom", 12, hold=False, inputs={})
        monkeypatch.setattr("teatree.core.agent_admission.read_capacity", lambda _running: two_seats)
        monkeypatch.setattr(orchestrate, "_plan_verdict", lambda: None)
        shipping_fast = tasks(1, phase="shipping", status=Task.Status.PENDING)[0]
        tasks(1, phase="shipping", status=Task.Status.PENDING)
        coding_fast = tasks(1, phase="coding", status=Task.Status.PENDING)[0]
        expedite_rows(Ticket.objects.filter(pk__in=[shipping_fast.ticket_id, coding_fast.ticket_id]))
        manifest = orchestrate.orchestrate_phase(claim=mode == "claim")
        assert sorted(entry.task_id for entry in manifest.entries) == sorted([shipping_fast.pk, coding_fast.pk])

    def test_the_area_spread_never_puts_ordinary_work_before_expedited_work(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Two seats; two expedited tasks in one repo, one ordinary task in another (grader reproduction).
        measured_places(monkeypatch, 2)
        monkeypatch.setattr(orchestrate, "_plan_verdict", lambda: None)
        first, second = tasks(2, phase="coding", status=Task.Status.PENDING)
        ordinary = tasks(1, phase="coding", status=Task.Status.PENDING)[0]
        Ticket.objects.filter(pk__in=[first.ticket_id, second.ticket_id]).update(repos=["example-group/a"])
        expedite_rows(Ticket.objects.filter(pk__in=[first.ticket_id, second.ticket_id]))
        Ticket.objects.filter(pk=ordinary.ticket_id).update(repos=["example-group/b"])
        manifest = orchestrate.orchestrate_phase(claim=False)
        assert ordinary.pk not in [entry.task_id for entry in manifest.entries]
        assert [entry.task_id for entry in manifest.entries] == [first.pk, second.pk]

    @pytest.mark.parametrize("mode", ["plan", "claim"])
    def test_the_older_task_of_equal_rank_gets_the_seat_whatever_its_phase(
        self, monkeypatch: pytest.MonkeyPatch, mode: str
    ) -> None:
        measured_places(monkeypatch, 1)
        one_seat = measured_runtime.Decision(1, "headroom", 12, hold=False, inputs={})
        monkeypatch.setattr("teatree.core.agent_admission.read_capacity", lambda _running: one_seat)
        monkeypatch.setattr(orchestrate, "_plan_verdict", lambda: None)
        older = tasks(1, phase="reviewing", status=Task.Status.PENDING)[0]
        Task.objects.filter(pk=older.pk).update(created_at=timezone.now() - timedelta(hours=2))
        tasks(1, phase="shipping", status=Task.Status.PENDING)
        manifest = orchestrate.orchestrate_phase(claim=mode == "claim")
        assert [entry.task_id for entry in manifest.entries] == [older.pk]

    def test_many_refused_rows_never_hide_a_fitting_row_further_down(self, monkeypatch: pytest.MonkeyPatch) -> None:
        measured_places(monkeypatch, 1)
        refused = tasks(8, phase="coding", status=Task.Status.PENDING)
        fitting = tasks(1, phase="coding", status=Task.Status.PENDING)[0]
        Task.objects.filter(pk=fitting.pk).update(admitted_at=timezone.now())

        class Verdict:
            @staticmethod
            def claim_denied_reason(_phase: str, *, seated: bool, **_row: int) -> str | None:
                return None if seated else "no seat"

        monkeypatch.setattr(orchestrate, "_plan_verdict", Verdict)
        manifest = orchestrate.orchestrate_phase(claim=False)
        assert [entry.task_id for entry in manifest.entries] == [fitting.pk]
        assert not {row.pk for row in refused} & {entry.task_id for entry in manifest.entries}

    def test_a_state_file_that_fails_to_parse_is_not_trusted(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("T3_DATA_DIR", str(tmp_path))
        monkeypatch.setattr(measured_runtime, "capacity_inputs", lambda: 12)
        broken = {
            "count": 12,
            "hold": False,
            "reason": "headroom",
            "decided_at": time.time(),
            "samples": [{"at": "soon", "metrics": {"cpu.busy": {"value": "lots"}}}],
        }
        (tmp_path / "admission-measurements.json").write_text(json.dumps(broken))
        decision = measured_runtime.read_capacity.__wrapped__(0)
        assert decision.reason in {"metrics-unavailable", "slots-unavailable"}
        assert decision.count <= 1

    def test_after_a_parse_failure_a_known_peril_uses_its_own_evidence_not_the_unreadable_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        now = time.time()
        monkeypatch.setenv("T3_DATA_DIR", str(tmp_path))
        monkeypatch.setattr(measured_runtime, "capacity_inputs", lambda: 12)
        claimed = {"disk.available": {"value": 9e10, "source": "os.statvfs(/w)", "age": 0.0, "scope": "v", "danger": 1}}
        broken = {
            "count": 12,
            "hold": False,
            "reason": "headroom",
            "decided_at": now,
            "inputs": claimed,
            "samples": [{"at": "soon", "metrics": {"cpu.busy": {"value": "lots"}}}],
        }
        (tmp_path / "admission-measurements.json").write_text(json.dumps(broken))
        own = {"disk.available": {"value": 0, "source": "os.statvfs(/w)", "age": 0.0, "scope": "v", "danger": 1.4e10}}
        monkeypatch.setitem(measured_runtime._PROCESS_PERIL, "last", ("peril: disk.available", now - 5, own))
        decision = measured_runtime.read_capacity.__wrapped__(2)
        assert decision.reason == "peril: disk.available"
        assert decision.inputs["disk.available"]["value"] == 0

    def test_two_higher_stage_reviews_keep_both_seats_over_a_coding_task_in_another_repo(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Two seats; two expedited reviews in repo A outrank an expedited coding task in repo B (grader reproduction).
        measured_places(monkeypatch, 2)
        monkeypatch.setattr(orchestrate, "_plan_verdict", lambda: None)
        first, second = tasks(2, phase="reviewing", status=Task.Status.PENDING)
        coding = tasks(1, phase="coding", status=Task.Status.PENDING)[0]
        Ticket.objects.filter(pk__in=[first.ticket_id, second.ticket_id]).update(repos=["example-group/a"])
        expedite_rows(Ticket.objects.filter(pk__in=[first.ticket_id, second.ticket_id]))
        Ticket.objects.filter(pk=coding.ticket_id).update(repos=["example-group/b"])
        expedite_rows(Ticket.objects.filter(pk=coding.ticket_id))
        manifest = orchestrate.orchestrate_phase(claim=False)
        assert sorted(entry.task_id for entry in manifest.entries) == sorted([first.pk, second.pk])

    def test_an_interactive_peril_refusal_shows_its_measured_evidence(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from teatree.core import dispatch_admission

        now = time.time()
        monkeypatch.setenv("T3_DATA_DIR", str(tmp_path))
        found = {
            "disk.available": {"value": 2.8e9, "source": "os.statvfs(/w)", "age": 0.0, "scope": "v", "danger": 1.4e10}
        }
        state = {"count": 3, "hold": True, "reason": "peril: disk.available", "decided_at": now, "peril_at": now}
        (tmp_path / "admission-measurements.json").write_text(json.dumps({**state, "inputs": found, "samples": []}))
        reason = dispatch_admission.dispatch_admission_denied_reason(session_id="s") or ""
        assert reason.startswith("peril: disk.available")
        assert "os.statvfs(/w)" in reason
        assert "danger=14000000000.0" in reason

    def test_age_decides_between_equal_rank_tasks_whatever_their_repos(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Two seats; three equal-rank tasks, the two oldest in the same repo (grader reproduction).
        measured_places(monkeypatch, 2)
        monkeypatch.setattr(orchestrate, "_plan_verdict", lambda: None)
        oldest, older, newest = tasks(3, phase="coding", status=Task.Status.PENDING)
        Ticket.objects.filter(pk=newest.ticket_id).update(repos=["example-group/b"])
        Ticket.objects.filter(pk=oldest.ticket_id).update(repos=["example-group/a"])
        manifest = orchestrate.orchestrate_phase(claim=False)
        assert [entry.task_id for entry in manifest.entries] == [oldest.pk, older.pk]
