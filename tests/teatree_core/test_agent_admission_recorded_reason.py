"""A headless refusal reaches the admission ledger with its reason in the ledger's fixed words."""

import datetime as dt
from pathlib import Path
from unittest.mock import patch

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor

from teatree.core import agent_admission as gate_mod
from teatree.core.admission.hold import AdmissionHold
from teatree.core.admission.lanes import LaneOccupancy
from teatree.core.admission.measured_admission import Decision
from teatree.core.admission_pressure import AdmissionPressure, QuotaSignal, admission_pressure
from teatree.core.agent_admission import AgentAdmission, HeadlessAdmissionStatus, agent_admission_verdict
from teatree.core.telemetry.admission import PressureSpanExporter, recent_pressure_observations

_INPUTS: dict[str, dict[str, float | str | None]] = {
    "cpu.some": {"value": 12.5, "source": "/proc/pressure/cpu", "scope": "host:4f2a", "age": 3.0, "danger": 40.0},
}
_NO_PRESSURE = AdmissionPressure(components=())


def _spent_week() -> AdmissionPressure:
    return admission_pressure(
        quota=QuotaSignal(
            fresh=True,
            all_accounts_exhausted=False,
            weekly_utilization=1.0,
            short_utilization=0.1,
            seconds_to_weekly_reset=3600.0,
        ),
    )


def _status(
    *,
    count: int = 4,
    occupied: int = 1,
    reason: str = "headroom",
    hold: bool = False,
    blocked: str = "",
    blocked_by: AdmissionHold = AdmissionHold.PAUSED,
    pressure: AdmissionPressure = _NO_PRESSURE,
) -> HeadlessAdmissionStatus:
    return HeadlessAdmissionStatus(
        capacity=Decision(count, reason, 12, hold=hold, inputs=_INPUTS),
        pressure=pressure,
        occupied=LaneOccupancy(expensive=occupied, review=0, retiring=0),
        blocked=blocked,
        blocked_by=blocked_by,
    )


def _recorded(directory: Path, status: HeadlessAdmissionStatus) -> tuple[AgentAdmission, dict[str, object]]:
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(PressureSpanExporter(directory=directory)))
    with (
        patch.object(gate_mod, "headless_admission_status", return_value=status),
        patch("teatree.core.telemetry.admission._provider", return_value=provider),
    ):
        verdict = agent_admission_verdict()
    rows = recent_pressure_observations(directory=directory, now=dt.datetime.now(tz=dt.UTC))
    assert len(rows) == 1
    return verdict, rows[0]


@pytest.mark.parametrize(
    ("status", "recorded"),
    [
        pytest.param(
            _status(count=3, occupied=3),
            "measured occupancy 3 at/over bound 3; headroom",
            id="every-seat-taken",
        ),
        pytest.param(
            _status(count=3, occupied=5, reason="holding: cpu.some, memory.available", hold=True),
            "measured occupancy 5 at/over bound 3; holding: cpu.some, memory.available",
            id="every-seat-taken-while-the-host-holds",
        ),
        pytest.param(
            _status(count=4, occupied=2, reason="peril: memory.available", hold=True),
            "peril: memory.available",
            id="host-in-peril-with-seats-left",
        ),
        pytest.param(
            _status(blocked="this worker is quiescing for a rolling deploy", blocked_by=AdmissionHold.RESTARTING),
            "claims held: restarting",
            id="worker-going-away",
        ),
        pytest.param(
            _status(blocked="the fleet is paused by ops@example.test until further notice"),
            "claims held: paused",
            id="claims-paused",
        ),
        pytest.param(
            _status(pressure=_spent_week()),
            "weekly window spent (100%) — no budget left to admit against",
            id="tokens-spent",
        ),
    ],
)
def test_a_refusal_is_recorded_with_its_reason(tmp_path: Path, status: HeadlessAdmissionStatus, recorded: str) -> None:
    verdict, row = _recorded(tmp_path, status)

    assert verdict.denied_reason() is not None
    assert row["admit"] is False
    assert row["reason"] == recorded


@pytest.mark.parametrize(
    ("status", "log_detail"),
    [
        pytest.param(_status(count=3, occupied=3), "/proc/pressure/cpu", id="every-seat-taken"),
        pytest.param(
            _status(count=4, occupied=2, reason="peril: memory.available", hold=True),
            "scope=host:4f2a",
            id="host-in-peril",
        ),
        pytest.param(
            _status(blocked="the fleet is paused by ops@example.test until further notice"),
            "ops@example.test",
            id="claims-paused",
        ),
    ],
)
def test_the_detail_of_a_refusal_stays_in_the_log_and_out_of_the_ledger(
    tmp_path: Path, status: HeadlessAdmissionStatus, log_detail: str
) -> None:
    verdict, row = _recorded(tmp_path, status)

    assert log_detail in str(verdict.denied_reason())
    assert not any(part in str(row["reason"]) for part in ("/proc", "host:", "source=", "ops@example.test"))


def test_an_admitted_probe_keeps_the_measured_reason(tmp_path: Path) -> None:
    verdict, row = _recorded(tmp_path, _status(count=4, occupied=1, reason="settling"))

    assert verdict.denied_reason() is None
    assert (row["admit"], row["reason"]) == (True, "settling")


def test_a_hold_source_the_ledger_does_not_name_is_recorded_as_unknown(tmp_path: Path) -> None:
    _verdict, row = _recorded(tmp_path, _status(blocked="held", blocked_by=AdmissionHold.UNREADABLE))

    assert (row["admit"], row["reason"]) == (False, "unknown")
