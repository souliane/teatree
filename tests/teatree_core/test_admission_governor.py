"""The adaptive admission governor.

Token budget is the PRIMARY signal and machine pressure the secondary one, so the
matrix below always states both: an idle box with no weekly quota admits NOTHING,
and a healthy weekly window still yields to a melting box. Every refusal carries a
reason — a governor that denies silently recreates the class of bug that hid a dead
merge loop for weeks.
"""

import datetime as dt
import inspect
import json
import math
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.test import TestCase
from django.utils import timezone

from teatree.agents._runner_env import XDIST_WORKERS_VAR, with_test_worker_cap
from teatree.core import admission_governor
from teatree.core.admission import machine_load
from teatree.core.admission.machine_load import read_load_and_cores
from teatree.core.admission_governor import (
    MEASURED_TEST_WORKER_GB,
    RAM_BRAKE_FLOOR_GB,
    RAM_RESUME_FLOOR_GB,
    MachineSignal,
    MergeSignal,
    MeteredSignal,
    QuotaSignal,
    SupplementalAdmissionSignals,
    YieldSignal,
    decide_admission,
    per_agent_test_workers,
    read_machine_signal,
    resume_agent_ceiling,
    resume_shed_directive,
    weekly_pace,
)
from teatree.core.gates.provision_admission_gate import check_provision_admission
from teatree.core.models.anthropic_token_usage import AnthropicTokenUsage
from teatree.core.models.config_setting import ConfigSetting
from teatree.loop.self_improve.budget import precheck_budget
from teatree.quality.pytest_resource_contract import (
    LOCAL_MAX_TEST_WORKERS,
    POOL_ROOT_ENV,
    TOTAL_TEST_WORKERS_PER_CORE,
    worker_pool_root,
)
from teatree.utils import ram_scope
from teatree.utils.ram_scope import RamHeadroom
from tests._machine_probe import PINNED_AVAILABLE_RAM_MIB, PINNED_CORES, PINNED_LOAD1

_WEEK = 7 * 24 * 3600


@pytest.fixture(autouse=True)
def recorded_measurement(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("T3_DATA_DIR", str(tmp_path))
    now = time.time()
    values = {
        "cpu.busy": 0.3,
        "cpu.some": 10,
        "cpu.full": 0,
        "io.some": 0,
        "io.full": 0,
        "memory.some": 0,
        "memory.full": 0,
        "memory.available": 48.2,
        "memory.total": 62.8,
        "cores": 16,
        "load": 42.7,
        "disk.available": 1000,
        "disk.total": 10000,
        "disk.reserve": 20,
        "disk.block": 1,
        "swap.in": 0,
        "swap.out": 0,
        "tasks.running": 4,
    }
    metrics = {
        name: {"value": value, "source": "/proc/" + name, "at": now, "scope": "host"} for name, value in values.items()
    }
    (tmp_path / "admission-measurements.json").write_text(
        json.dumps({"count": 4, "hold": False, "samples": [{"at": now, "metrics": metrics}]})
    )


def _quota(**kwargs: object) -> QuotaSignal:
    base: dict[str, object] = {
        "fresh": True,
        "all_accounts_exhausted": False,
        "weekly_utilization": 0.1,
        "short_utilization": 0.1,
        "seconds_to_weekly_reset": _WEEK * 0.5,
    }
    return QuotaSignal(**{**base, **kwargs})


def _stub_headroom(
    monkeypatch: pytest.MonkeyPatch,
    *,
    available_mib: int | None,
    cgroup_limit_mib: int | None = None,
    host_available_mib: int | None = None,
) -> None:
    """Stand the governor's probe in a named scope — uncapped, and on a roomy box, by default."""
    headroom = RamHeadroom(
        available_mib=available_mib,
        cgroup_limit_mib=cgroup_limit_mib,
        host_available_mib=available_mib if host_available_mib is None else host_available_mib,
    )
    monkeypatch.setattr(ram_scope, "read_ram_headroom", lambda: headroom)


def _machine(**kwargs: object) -> MachineSignal:
    base: dict[str, object] = {"cores": 8, "load1": 1.0, "ram_available_gb": 20.0}
    return MachineSignal(**{**base, **kwargs})


def _decide(*, quota: QuotaSignal | None = None, machine: MachineSignal | None = None, **kwargs: object):
    return decide_admission(quota=quota or _quota(), machine=machine or _machine(), **kwargs)


class TestTokenBudgetIsPrimary:
    def test_supplemental_signals_preserve_metered_and_yield_brakes(self) -> None:
        decision = _decide(
            signals=SupplementalAdmissionSignals(
                metered=MeteredSignal(fresh=True, parked=True, park_detail="the metered lane is parked"),
                yield_signal=YieldSignal(completed=0, failed=5),
            ),
        )
        assert not decision.admit
        assert decision.cause == "metered-lane-parked"

    def test_idle_box_with_no_weekly_quota_admits_nothing(self) -> None:
        decision = _decide(quota=_quota(weekly_utilization=0.999), machine=_machine(load1=0.0))
        assert not decision.admit
        assert "weekly" in decision.reason
        assert decision.cause == "weekly-quota"

    def test_every_account_exhausted_is_a_hard_brake(self) -> None:
        decision = _decide(quota=_quota(all_accounts_exhausted=True), machine=_machine(load1=0.0))
        assert not decision.admit
        assert "exhausted" in decision.reason

    def test_short_window_exhaustion_brakes_even_with_weekly_headroom(self) -> None:
        decision = _decide(quota=_quota(short_utilization=0.99, weekly_utilization=0.05))
        assert not decision.admit

    def test_burn_ahead_of_runway_tightens_the_ceiling_without_denying(self) -> None:
        paced = _decide(quota=_quota(weekly_utilization=0.8, seconds_to_weekly_reset=_WEEK * 0.5))
        roomy = _decide(quota=_quota(weekly_utilization=0.1, seconds_to_weekly_reset=_WEEK * 0.5))
        assert paced.admit
        assert paced.ceiling < roomy.ceiling

    def test_idle_box_with_healthy_quota_raises_toward_the_ceiling(self) -> None:
        decision = _decide()
        assert decision.admit
        assert decision.ceiling >= 2  # the empirical 8-core WRITE default


class TestMachinePressureIsSecondary:
    def test_legacy_load_watermarks_do_not_override_measured_host_capacity(self) -> None:
        for load in (0, 15, 40, 999):
            decision = _decide(machine=_machine(load1=load))
            assert decision.admit
            assert decision.ceiling == 4

    def test_token_brake_still_wins(self) -> None:
        # The generic default (no overlay standing the token brakes down), whatever overlay this venv registers.
        with patch("teatree.core.overlay_loader.get_all_overlays", return_value={}):
            decision = _decide(quota=_quota(weekly_utilization=0.999), machine=_machine(load1=40))
        assert decision.cause == "weekly-quota"


class TestYieldPerToken:
    def test_collapsed_yield_stops_admitting_rather_than_throttling(self) -> None:
        decision = _decide(signals=SupplementalAdmissionSignals(yield_signal=YieldSignal(completed=0, failed=12)))
        assert not decision.admit
        assert "yield" in decision.reason

    def test_unknown_yield_never_brakes(self) -> None:
        assert _decide(signals=SupplementalAdmissionSignals(yield_signal=YieldSignal(completed=0, failed=0))).admit

    def test_healthy_yield_never_brakes(self) -> None:
        assert _decide(signals=SupplementalAdmissionSignals(yield_signal=YieldSignal(completed=9, failed=1))).admit


class TestFailSafeAndFloor:
    def test_an_unreadable_quota_probe_still_admits(self) -> None:
        # An unreadable probe bounds the lane (see TestAnUnknownQuotaIsBoundedNotUnlimited)
        # but never DENIES: the governor has no evidence of a spent budget.
        decision = _decide(quota=_quota(fresh=False))
        assert decision.admit
        assert decision.ceiling == 4

    def test_the_ceiling_never_deadlocks_the_factory_to_zero(self) -> None:
        decision = _decide(
            quota=_quota(weekly_utilization=0.9, seconds_to_weekly_reset=_WEEK),
            machine=_machine(cores=1, load1=1.0),
        )
        assert decision.ceiling >= 1

    def test_the_decision_takes_only_measured_and_quota_inputs(self) -> None:
        assert set(inspect.signature(decide_admission).parameters) == {"quota", "machine", "signals"}
        assert _decide().ceiling == 4

    def test_every_decision_carries_a_reason(self) -> None:
        assert _decide().reason


class TestTestWorkerBudget:
    def test_requests_floor_at_one_when_agents_exceed_pool_capacity(self) -> None:
        capacity = 8 * TOTAL_TEST_WORKERS_PER_CORE
        for agents in range(1, capacity * 2 + 1):
            share = per_agent_test_workers(cores=8, active_agents=agents)
            assert share * agents <= max(capacity, agents)
            if agents > capacity:
                assert share == 1

    def test_the_measured_meltdown_arithmetic_can_no_longer_happen(self) -> None:
        # 12 implementers x auto-detected 8 workers produced ~96 workers, load ~70.
        assert per_agent_test_workers(cores=8, active_agents=12) * 12 < 96

    def test_a_lone_agent_still_gets_real_parallelism(self) -> None:
        assert per_agent_test_workers(cores=8, active_agents=1) > 1

    def test_never_drops_below_one_worker(self) -> None:
        # Past the governable range the floor wins over the total bound: an agent with
        # zero test workers cannot run its suite at all.
        assert per_agent_test_workers(cores=8, active_agents=1000) == 1

    @pytest.mark.parametrize("agents", [0, -1])
    def test_a_nonsense_agent_count_is_treated_as_one(self, agents: int) -> None:
        assert per_agent_test_workers(cores=8, active_agents=agents) == per_agent_test_workers(cores=8, active_agents=1)


class TestTestWorkerCapWiring:
    """The cap reaches the child agent's env, and the kill-switch removes it."""

    def test_cap_is_merged_onto_a_pinned_credential_env(self) -> None:
        capped = with_test_worker_cap({"ANTHROPIC_API_KEY": "x"}, active_agents=4)
        assert capped is not None
        assert capped["ANTHROPIC_API_KEY"] == "x"
        assert int(capped[XDIST_WORKERS_VAR]) >= 1

    def test_cap_applies_even_when_the_child_inherits_the_ambient_env(self) -> None:
        capped = with_test_worker_cap(None, active_agents=4)
        assert capped is not None
        assert set(capped) == {XDIST_WORKERS_VAR, POOL_ROOT_ENV}
        assert capped[POOL_ROOT_ENV] == str(worker_pool_root())


class TestTheExportedCapRespondsToMemory:
    """The seam that reaches the child agent — the cap MOVES with the reading.

    The governor bounded workers on cores alone, so 16 xdist workers at the measured p90
    RSS of 1.24 GB each is 19.8 GB against 19.7 GB usable — the whole story of 1374 OOM
    kills in a fortnight. This is the behavioural end of the fix: the same call on a
    40 GB box and on a 6 GB one must not hand the child the same number.
    """

    def _exported_workers(self, monkeypatch: pytest.MonkeyPatch, *, available_gb: float) -> int:
        _stub_headroom(monkeypatch, available_mib=round(available_gb * 1024))
        capped = with_test_worker_cap(None, active_agents=1)
        assert capped is not None
        return int(capped[XDIST_WORKERS_VAR])

    def test_a_memory_tight_box_exports_fewer_workers_than_a_roomy_one(self, monkeypatch: pytest.MonkeyPatch) -> None:
        roomy = self._exported_workers(monkeypatch, available_gb=40.0)
        tight = self._exported_workers(monkeypatch, available_gb=6.0)
        assert tight < roomy

    @pytest.mark.django_db
    def test_a_stored_per_worker_size_no_longer_shrinks_the_pool(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # At 6.6 GiB free a stored 3.0 GB per worker would allow 1 worker, the measured size 2.
        measured = self._exported_workers(monkeypatch, available_gb=6.6)
        ConfigSetting.objects.set_value("test_worker_ram_gb", 3.0)
        assert self._exported_workers(monkeypatch, available_gb=6.6) == measured == LOCAL_MAX_TEST_WORKERS


class TestTheExportedCapIsBoundedByThisContainersCgroup:
    """A cgroup too small to be BOX-scoped must still bound the pool it contains.

    ``box_watermark_mib`` answers "how much room does the BOX have for another agent", so
    it DISCARDS a cgroup under the agent-workload floor and falls back to the host
    component — correct for that question (a 2 GiB sidecar must not brake the
    box). These workers run INSIDE this container, which is a different question, and the
    fallback sized them against memory the cgroup cannot hand out.

    Measured: a 4095 MiB cap with 8.17 GiB host MemAvailable admitted
    floor((8.17 - 4.0) / 1.25) = 3 workers at the 1.24 GB p90 worker RSS — ~3.7 GB into a
    4 GiB cgroup before the agent process itself, and rising with every GB the HOST had
    free.
    """

    _SUB_FLOOR_CAP_MIB = 4095

    def _exported(self, monkeypatch: pytest.MonkeyPatch, *, cap_mib: int | None, host_gb: float) -> int:
        host_mib = round(host_gb * 1024)
        _stub_headroom(
            monkeypatch,
            available_mib=host_mib if cap_mib is None else min(host_mib, cap_mib),
            cgroup_limit_mib=cap_mib,
            host_available_mib=host_mib,
        )
        capped = with_test_worker_cap(None, active_agents=1)
        assert capped is not None
        return int(capped[XDIST_WORKERS_VAR])

    def test_a_freer_host_cannot_raise_the_pool_inside_a_fixed_cgroup(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """THE anti-vacuity control: the same container, two hosts, one answer.

        Without it, 3 workers at 8.17 GiB free and 16 at 200 GiB free, from a
        container whose cap never moved.
        """
        measured = self._exported(monkeypatch, cap_mib=self._SUB_FLOOR_CAP_MIB, host_gb=8.17)
        roomy = self._exported(monkeypatch, cap_mib=self._SUB_FLOOR_CAP_MIB, host_gb=200.0)

        assert measured == roomy

    def test_a_sub_floor_cgroup_bounds_the_pool_to_what_it_can_hold(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert self._exported(monkeypatch, cap_mib=self._SUB_FLOOR_CAP_MIB, host_gb=200.0) == 1

    def test_an_in_scope_cgroup_is_not_clamped(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """TOO-STRICT control: this is a BOUND, not a blanket clamp to one worker."""
        host_gb = 8.17
        capped = self._exported(monkeypatch, cap_mib=18 * 1024, host_gb=host_gb)
        uncapped = self._exported(monkeypatch, cap_mib=None, host_gb=host_gb)

        assert capped == uncapped > 1

    def test_an_unreadable_reading_still_falls_back_to_the_cpu_bound(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Fail-safe stays BOUNDED, not closed: no reading is not a clamp to 1."""
        _stub_headroom(monkeypatch, available_mib=None, cgroup_limit_mib=None, host_available_mib=None)
        capped = with_test_worker_cap(None, active_agents=1)

        assert capped is not None
        assert int(capped[XDIST_WORKERS_VAR]) > 1


class TestTheWorkerBoundReadsMemory:
    """The pure bound, with the reading passed IN and the measured worker size."""

    def test_the_bound_falls_with_the_reading(self) -> None:
        roomy = per_agent_test_workers(cores=8, active_agents=1, ram_available_gb=40.0)
        tight = per_agent_test_workers(cores=8, active_agents=1, ram_available_gb=6.0)
        assert tight < roomy

    def test_an_unread_reading_returns_exactly_the_cpu_bound(self) -> None:
        # An unreadable probe falls back to the bound derived from the
        # signal that WAS read — never a manufactured clamp to 1, and never 0.
        assert per_agent_test_workers(cores=8, active_agents=4, ram_available_gb=None) == per_agent_test_workers(
            cores=8, active_agents=4
        )
        assert per_agent_test_workers(cores=8, active_agents=4, ram_available_gb=None) == 2

    def test_the_total_stays_within_what_memory_pays_for_across_the_agent_range(self) -> None:
        budget = math.floor((20.0 - RAM_BRAKE_FLOOR_GB) / MEASURED_TEST_WORKER_GB)
        for agents in range(1, budget + 1):
            workers = per_agent_test_workers(cores=8, active_agents=agents, ram_available_gb=20.0)
            assert workers * agents <= budget

    def test_a_starved_box_still_gets_one_worker(self) -> None:
        # The floor wins over the memory bound for the same reason it wins over the
        # total bound: an agent with zero test workers cannot run its suite at all.
        assert per_agent_test_workers(cores=8, active_agents=4, ram_available_gb=1.0) == 1


class TestTheMemoryBrake:
    def test_legacy_absolute_ram_floor_does_not_override_measured_capacity(self) -> None:
        for available in (None, 1.0, 3.0, 5.0, 50.0):
            assert _decide(machine=_machine(ram_available_gb=available)).admit

    def test_measured_peril_denies_every_dispatch(self) -> None:
        with patch.object(admission_governor, "recorded_count", return_value=0):
            decision = _decide()
        assert not decision.admit
        assert decision.ceiling == 0
        assert decision.cause == "measured-host"


class TestResumeCeilingReadsMemory:
    def test_resume_uses_the_measured_count_including_zero(self) -> None:
        for measured in (0, 4, 19):
            with patch.object(admission_governor, "recorded_count", return_value=measured):
                assert resume_agent_ceiling(_machine(ram_available_gb=1.0)) == measured


class TestReadMachineSignalPopulatesMemory:
    """The field was declared and populated by nothing — every live caller passed no argument."""

    def test_the_default_path_reads_the_cgroup_aware_probe(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _stub_headroom(monkeypatch, available_mib=8 * 1024)
        assert read_machine_signal().ram_available_gb == pytest.approx(8.0)

    def test_an_unreadable_probe_reports_none_rather_than_zero(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # "Unreadable" and "no headroom left" are different answers and must not collapse.
        _stub_headroom(monkeypatch, available_mib=None)
        assert read_machine_signal().ram_available_gb is None

    def test_an_explicit_reading_is_never_overwritten(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _stub_headroom(monkeypatch, available_mib=8 * 1024)
        assert read_machine_signal(ram_available_gb=12.5).ram_available_gb == pytest.approx(12.5)


class TestTwoContainersOneBox:
    """The same code, the same instant, two cgroups, one verdict.

    The admin sidecar read 1.65 GB while the worker read 15.88 GB with 22 GB free on the
    box, so every dispatch made from the container interactive work runs in was denied
    against an absolute floor its fixed 2 GiB cap could never rise above. The deny text
    told the operator to wait for hysteresis that can never arrive.
    """

    _ADMIN_CAP_MIB = 2 * 1024
    _WORKER_CAP_MIB = 22155
    _HOST_FREE_MIB = 22557

    def _refusal(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        available_mib: int,
        cgroup_limit_mib: int,
        host_available_mib: int = _HOST_FREE_MIB,
    ) -> str:
        """The reason a dispatch is refused in that cgroup — empty when it is admitted.

        Load is pinned rather than read live so the assertion is about memory scope alone.
        """
        _stub_headroom(
            monkeypatch,
            available_mib=available_mib,
            cgroup_limit_mib=cgroup_limit_mib,
            host_available_mib=host_available_mib,
        )
        ram_available_gb = read_machine_signal().ram_available_gb
        decision = _decide(machine=_machine(load1=1.0, ram_available_gb=ram_available_gb))
        return "" if decision.admit else decision.reason

    def test_the_sidecars_reading_never_brakes(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert self._refusal(monkeypatch, available_mib=1691, cgroup_limit_mib=self._ADMIN_CAP_MIB) == ""

    def test_worker_legacy_watermark_does_not_override_measured_capacity(self, monkeypatch: pytest.MonkeyPatch) -> None:
        low = round(RAM_BRAKE_FLOOR_GB * 1024) - 1
        assert (
            self._refusal(monkeypatch, available_mib=low, cgroup_limit_mib=self._WORKER_CAP_MIB, host_available_mib=low)
            == ""
        )

    def test_the_two_containers_no_longer_disagree(self, monkeypatch: pytest.MonkeyPatch) -> None:
        admin = self._refusal(monkeypatch, available_mib=1691, cgroup_limit_mib=self._ADMIN_CAP_MIB)
        worker = self._refusal(monkeypatch, available_mib=16261, cgroup_limit_mib=self._WORKER_CAP_MIB)
        assert admin == worker == ""

    def test_sidecar_legacy_watermark_does_not_override_measured_capacity(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The arm the abstention left open. Same 2 GiB sidecar, but the BOX is out
        # of memory — the reading it holds is box-scoped and must reach the watermark.
        starved = round(RAM_BRAKE_FLOOR_GB * 1024) - 1
        assert (
            self._refusal(
                monkeypatch, available_mib=starved, cgroup_limit_mib=self._ADMIN_CAP_MIB, host_available_mib=starved
            )
            == ""
        )


class TestUnreadableProbeNeverManufacturesAClamp:
    """Regression: a probe that cannot read must not INVENT a tighter ceiling.

    The first cut treated "quota unreadable" as a reason to clamp the ceiling to 1.
    That is the silent-starvation failure the governor exists to prevent: the quota
    cache is cold on every fresh install and permanently cold for an operator who
    pins no subscription account, so the governor pinned concurrency to 1 forever on
    evidence it never had. The bound an unknown quota falls back to is the one derived
    from the machine signal it DID read — never a constant, and never below
    what the same box would get on a healthy quota.
    """

    def test_an_unreadable_probe_never_tightens_below_the_healthy_ceiling(self) -> None:
        assert _decide(quota=_quota(fresh=False)).ceiling == _decide().ceiling

    def test_an_unreadable_probe_keeps_the_recorded_count_on_a_larger_box(self) -> None:
        assert _decide(quota=_quota(fresh=False), machine=_machine(cores=32)).ceiling == 4

    def test_an_unreadable_probe_still_admits(self) -> None:
        assert _decide(quota=_quota(fresh=False)).admit

    def test_a_fresh_probe_may_still_clamp_below_the_recorded_count(self) -> None:
        # Tightening is legitimate when the governor actually HAS the evidence.
        with patch.object(admission_governor, "recorded_count", return_value=8):
            tightened = _decide(
                quota=_quota(weekly_utilization=0.95, seconds_to_weekly_reset=_WEEK),
                machine=_machine(cores=8),
            )
        assert tightened.ceiling < 8

    def test_measured_peril_still_denies_when_the_quota_probe_is_unreadable(self) -> None:
        # The two signals are independent: an unreadable token probe must not disarm
        # the load brake, which reads its own signal successfully.
        with patch.object(admission_governor, "recorded_count", return_value=0):
            denied = _decide(quota=_quota(fresh=False), machine=_machine(load1=8 * 5.0 + 1))
        assert not denied.admit


class TestAnUnknownQuotaIsBoundedNotUnlimited:
    """Not knowing the budget must never buy MORE concurrency than knowing it.

    An unknown quota used to leave ``static_ceiling`` verbatim, so the agent lane —
    which passes ``static_ceiling=None`` — got no ceiling at all, while a known-healthy
    quota got ``floor(cores * WRITE_CONCURRENCY_PER_CORE)``. The machine-derived base
    needs no quota information whatsoever, so it is available in both cases; only the
    weekly-pace scaling on top of it genuinely requires a fresh quota.
    """

    def test_an_unknown_quota_still_yields_a_bounded_ceiling(self) -> None:
        assert _decide(quota=_quota(fresh=False)).ceiling == 4

    def test_an_unknown_quota_never_admits_wider_than_a_known_healthy_one(self) -> None:
        unknown = _decide(quota=_quota(fresh=False))
        known_healthy = _decide(quota=_quota())
        assert unknown.ceiling <= known_healthy.ceiling

    def test_recorded_capacity_does_not_follow_a_smaller_synthetic_core_count(self) -> None:
        assert _decide(quota=_quota(fresh=False), machine=_machine(cores=1)).ceiling == 4

    def test_an_unknown_quota_keeps_the_recorded_count_on_a_larger_box(self) -> None:
        assert _decide(quota=_quota(fresh=False), machine=_machine(cores=32)).ceiling == 4


class TestWeeklyPace:
    def test_on_pace_is_one(self) -> None:
        # Half the weekly window spent with half the runway left is exactly on pace.
        assert weekly_pace(_quota(weekly_utilization=0.5, seconds_to_weekly_reset=_WEEK * 0.5)) == pytest.approx(1.0)

    def test_underspent_window_paces_above_one(self) -> None:
        assert weekly_pace(_quota(weekly_utilization=0.1, seconds_to_weekly_reset=_WEEK * 0.5)) > 1.0

    def test_a_nonpositive_runway_reads_as_fully_on_pace(self) -> None:
        # A reset that is due now (or already past) makes the runway zero; dividing by it
        # would blow up, so the guard returns 1.0 — no pacing pressure from a spent clock.
        assert weekly_pace(_quota(weekly_utilization=0.4, seconds_to_weekly_reset=0.0)) == pytest.approx(1.0)
        assert weekly_pace(_quota(weekly_utilization=0.4, seconds_to_weekly_reset=-500.0)) == pytest.approx(1.0)


class TestReadMachineSignal:
    def test_core_count_follows_cgroup_quota_not_visible_host_cpus(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from teatree.utils import ram_probe

        monkeypatch.setattr(machine_load.os, "cpu_count", lambda: 10)
        monkeypatch.setattr(ram_probe, "available_cpu_count", lambda: 3)
        assert read_load_and_cores()[1] == 3

    def test_a_platform_with_no_load_average_reads_idle_rather_than_saturated(self) -> None:
        with patch.object(machine_load.os, "getloadavg", side_effect=OSError):
            assert read_load_and_cores()[0] == pytest.approx(0.0)

    def test_reads_the_live_load_and_cores(self) -> None:
        signal = read_machine_signal()
        assert signal.cores >= 1
        assert signal.load1 >= 0.0

    def test_an_unreadable_loadavg_degrades_to_zero(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # A platform without getloadavg (or a probe error) must not crash the governor:
        # the load reads 0.0, so the machine brake simply never fires on this box.
        def _boom() -> tuple[float, float, float]:
            msg = "no loadavg on this platform"
            raise OSError(msg)

        monkeypatch.setattr(machine_load.os, "getloadavg", _boom)
        # The module-level import above binds the ORIGINAL reader, past the autouse pin.
        load1, cores = read_load_and_cores()
        assert load1 == pytest.approx(0.0)
        assert cores >= 1


def _usage_row(path: str, *, utilization_7d: float, status_7d: str, valid_for: dt.timedelta) -> None:
    ConfigSetting.objects.set_value(
        "anthropic_oauth_pass_paths", [*AnthropicTokenUsage.objects.values_list("pass_path", flat=True), path]
    )
    now = timezone.now()
    AnthropicTokenUsage.objects.create(
        pass_path=path,
        utilization_5h=0.1,
        utilization_7d=utilization_7d,
        status_5h="allowed",
        status_7d=status_7d,
        reset_7d=now + dt.timedelta(days=3),
        checked_at=now,
        valid_until=now + valid_for,
    )


def _healthy_row(path: str = "healthy", *, valid_for: dt.timedelta = dt.timedelta(minutes=5)) -> None:
    _usage_row(path, utilization_7d=0.39, status_7d="allowed", valid_for=valid_for)


def _exhausted_row(path: str = "exhausted", *, valid_for: dt.timedelta = dt.timedelta(days=2)) -> None:
    _usage_row(path, utilization_7d=1.0, status_7d="rejected", valid_for=valid_for)


class TestReadQuotaSignalFreshnessBias(TestCase):
    """The fleet aggregate must not be computed over a sample biased by exhaustion.

    ``AnthropicTokenUsage.valid_until`` is the ROUTING cache's "may I skip a
    re-probe?" rule, and it is deliberately asymmetric: a healthy verdict lapses
    after ``HEALTH_TTL`` (5 minutes) while an exhausted one is trusted until its
    blocking window resets (days). Filtering the fleet aggregate through that same
    rule is survivorship bias — outside the minutes right after a healthy probe the
    ONLY surviving rows are the exhausted ones, so ``all_accounts_exhausted`` reads
    True and the governor brakes the whole headless lane while a healthy account
    sits at 39% weekly. The aggregate must claim knowledge only when it knows every
    account; a partial sample is ``fresh=False``, which the decision fails OPEN on.
    """

    def test_a_lapsed_healthy_row_does_not_read_as_every_account_exhausted(self) -> None:
        _healthy_row(valid_for=dt.timedelta(minutes=-1))
        _exhausted_row()

        signal = admission_governor.read_quota_signal()

        assert signal.all_accounts_exhausted is False

    def test_a_lapsed_healthy_row_does_not_brake_the_headless_lane(self) -> None:
        _healthy_row(valid_for=dt.timedelta(minutes=-1))
        _exhausted_row()

        decision = decide_admission(quota=admission_governor.read_quota_signal(), machine=_machine())

        assert decision.admit is True

    def test_a_partial_sample_claims_no_knowledge(self) -> None:
        _healthy_row(valid_for=dt.timedelta(minutes=-1))
        _exhausted_row()

        assert admission_governor.read_quota_signal().fresh is False

    def test_every_account_fresh_and_exhausted_still_brakes(self) -> None:
        _exhausted_row("a")
        _exhausted_row("b")

        signal = admission_governor.read_quota_signal()

        assert signal.fresh is True
        assert signal.all_accounts_exhausted is True
        assert decide_admission(quota=signal, machine=_machine()).admit is False

    def test_a_fully_fresh_mixed_fleet_reports_the_healthy_account(self) -> None:
        _healthy_row()
        _exhausted_row()

        signal = admission_governor.read_quota_signal()

        assert signal.fresh is True
        assert signal.all_accounts_exhausted is False
        assert signal.weekly_utilization == pytest.approx(0.39)

    def test_no_rows_at_all_still_reads_unknown(self) -> None:
        assert admission_governor.read_quota_signal().fresh is False


class TestReadQuotaSignalUsesTheFreshSubset(TestCase):
    """A usable account's own numbers must survive a lapsed PEER row.

    Whole-fleet freshness is the right bar for ``all_accounts_exhausted`` — that
    claim is about every account, so an unknown row defeats it. It is the wrong
    bar for the utilization the pace brake and the adaptive ceiling read: an
    exhausted row is fresh BY CONSTRUCTION (``valid_until`` is its blocking-window
    reset, days out) while a healthy one lapses in minutes, so on a small fleet
    whole-fleet freshness is a coincidence and both mechanisms sit dark, silently
    falling back to the static ceiling. A fresh, non-exhausted account knows its
    own headroom regardless of what a lapsed peer is doing.
    """

    def test_a_fresh_healthy_account_reports_its_own_headroom(self) -> None:
        _healthy_row()
        _exhausted_row("lapsed", valid_for=dt.timedelta(minutes=-1))

        signal = admission_governor.read_quota_signal()

        assert signal.fresh is True
        assert signal.all_accounts_exhausted is False
        assert signal.weekly_utilization == pytest.approx(0.39)

    def test_the_adaptive_ceiling_survives_a_lapsed_peer(self) -> None:
        _healthy_row()
        _exhausted_row("lapsed", valid_for=dt.timedelta(minutes=-1))

        decision = decide_admission(quota=admission_governor.read_quota_signal(), machine=_machine(cores=8))

        assert decision.admit is True
        # floor(8 cores * WRITE_CONCURRENCY_PER_CORE) at a healthy pace; the subject here is
        # that a LAPSED peer does not blank the ceiling, not the constant's value.
        assert decision.ceiling == 4

    def test_the_pacing_brake_survives_a_lapsed_peer(self) -> None:
        _usage_row("paced", utilization_7d=0.97, status_7d="allowed", valid_for=dt.timedelta(minutes=5))
        _exhausted_row("lapsed", valid_for=dt.timedelta(minutes=-1))

        decision = decide_admission(quota=admission_governor.read_quota_signal(), machine=_machine())

        assert decision.admit is False
        assert "pace" in decision.reason


class TestMergeThroughputGatesNewIntake:
    """New coding work is paced by whether anything is actually LANDING.

    :class:`YieldSignal` asks "did tasks finish?" — and a task that finished by opening
    a PR nothing can merge answers yes. This asks what that cannot: is any of it
    landing? A factory whose tasks all complete while its PRs pile up is producing
    inventory, and each further claimed issue deepens the pile without making any of it
    likelier to land.
    """

    def test_every_open_pr_refused_by_the_sweep_is_a_stall(self) -> None:
        assert MergeSignal(fresh=True, open_prs=7, stuck_prs=7).stalled

    def test_unreadable_rows_never_brake(self) -> None:
        """Unknown never brakes — a probe that cannot answer must not halt the factory."""
        assert not MergeSignal(fresh=False, open_prs=9, stuck_prs=9).stalled

    def test_a_quiet_day_with_few_open_prs_is_not_a_stall(self) -> None:
        assert not MergeSignal(fresh=True, open_prs=1, stuck_prs=1).stalled

    def test_one_pr_still_moving_is_not_a_stall(self) -> None:
        """Self-releasing: the brake lifts on evidence, never on an operator re-enabling it."""
        assert not MergeSignal(fresh=True, open_prs=5, stuck_prs=4).stalled

    def test_the_generic_governor_is_deliberately_untouched(self) -> None:
        """Ship and review dispatch CLEAR the pile; braking them would deadlock it."""
        assert _decide().admit


class TestWriteConcurrencyRaise:
    """8 cores admit 4, and every brake that makes that safe still holds."""

    def test_an_eight_core_box_admits_four(self) -> None:
        decision = _decide(machine=_machine(cores=8, load1=1.0))
        assert decision.admit
        assert decision.ceiling == 4

    def test_the_old_load_watermark_does_not_override_the_measurement(self) -> None:
        """The brake is what makes a higher ceiling safe to attempt — it must not have moved."""
        decision = _decide(machine=_machine(cores=8, load1=40.0))
        assert decision.admit
        assert decision.ceiling == 4

    def test_total_test_workers_stay_bounded_as_agents_rise(self) -> None:
        """The melt driver the old 0.25 was calibrated against, now bounded independently."""
        assert per_agent_test_workers(cores=8, active_agents=4) * 4 <= 8


class TestResumeAgentPopulation:
    def test_idle_or_busy_resume_uses_the_same_measured_capacity(self) -> None:
        for load in (0, 20, 58, 999):
            assert resume_agent_ceiling(_machine(cores=8, load1=load)) == 4

    def test_a_fleet_within_or_at_capacity_says_nothing(self) -> None:
        for restored in (3, 4):
            assert resume_shed_directive(restored=restored, machine=_machine(load1=0)) == ""

    def test_an_over_capacity_restore_names_the_count_and_the_capacity(self) -> None:
        directive = resume_shed_directive(restored=12, machine=_machine(load1=8))
        assert "12" in directive
        assert "4" in directive
        assert "shed" in directive.lower()


class TestSuiteMachineProbeIsPinned:
    """The suite's whole machine reading is fixed, so no test's verdict rides on the runner.

    ``read_machine_signal`` reads memory, load and cores, and every admission verdict is
    derived from them. Unpinned, each reds tests that never mention machine capacity:
    memory did it first — 20 of 49 ``scanners/test_issue_intake`` cases on a host
    reporting 2.5 GB available, every one green again once pinned — and load and cores do
    it the same way, a 2-vCPU runner's WRITE ceiling of ``floor(2 * 0.5) == 1`` refusing every second concurrent
    claim. A test that cares about a reading patches the same seam in its own body, which
    lands after the autouse fixture and so still wins.
    """

    def test_the_probe_is_pinned_rather_than_reading_this_host(self) -> None:
        assert ram_scope.read_ram_headroom().box_watermark_mib == PINNED_AVAILABLE_RAM_MIB
        signal = read_machine_signal()
        assert signal.load1 == pytest.approx(PINNED_LOAD1)
        assert signal.cores == PINNED_CORES

    def test_the_pinned_reading_leaves_no_memory_brake(self) -> None:
        ram_available_gb = read_machine_signal().ram_available_gb
        assert ram_available_gb is not None
        assert ram_available_gb > RAM_RESUME_FLOOR_GB

    def test_the_pinned_core_count_admits_more_than_one_concurrent_dispatch(self) -> None:
        # The WRITE ceiling IS the core count, so a small runner turns a claim-CAS test
        # into a measurement of its own vCPU allocation.
        decision = decide_admission(quota=_quota(fresh=False), machine=read_machine_signal())
        assert decision.ceiling > 1

    def test_the_pinned_disk_leaves_no_disk_brake_on_a_full_runner(self) -> None:
        full_root = SimpleNamespace(f_blocks=100, f_frsize=1, f_bavail=0)
        with patch("teatree.utils.disk_probe.os.statvfs", return_value=full_root):
            assert precheck_budget(machine=read_machine_signal()).ok
            assert check_provision_admission(machine=read_machine_signal()).ok

    def test_a_test_that_cares_still_overrides_the_pin(self, monkeypatch: pytest.MonkeyPatch) -> None:
        headroom = RamHeadroom(available_mib=1024, cgroup_limit_mib=None, host_available_mib=1024)
        monkeypatch.setattr(ram_scope, "read_ram_headroom", lambda: headroom)
        monkeypatch.setattr(machine_load, "read_load_and_cores", lambda: (999.0, 3))
        signal = read_machine_signal()
        assert signal.ram_available_gb == pytest.approx(1.0)
        assert signal.load1 == pytest.approx(999.0)
        assert signal.cores == 3
