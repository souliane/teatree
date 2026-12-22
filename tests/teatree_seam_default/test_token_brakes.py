import pytest

from teatree.core import admission_governor
from teatree.core.admission.write_ceiling import budget_capacity
from teatree.core.admission_governor import SupplementalAdmissionSignals, decide_admission
from teatree.core.admission_pressure import (
    UNREAD_QUOTA,
    WEEKLY_WINDOW_SECONDS,
    MachineSignal,
    MeteredSignal,
    QuotaSignal,
)
from teatree.seam_default import runtime_facet

pytestmark = pytest.mark.django_db

HEALTHY = MachineSignal(cores=8, load1=0.0, ram_available_gb=32.0)
EXHAUSTED = QuotaSignal(
    fresh=True,
    all_accounts_exhausted=False,
    weekly_utilization=0.99,
    short_utilization=0.0,
    seconds_to_weekly_reset=0.0,
)


class TestTokenBrakes:
    @pytest.mark.parametrize("enabled", [False, True])
    @pytest.mark.parametrize("metered", [False, True])
    def test_token_pressure_is_optional(self, monkeypatch: pytest.MonkeyPatch, *, enabled: bool, metered: bool) -> None:
        monkeypatch.setattr(runtime_facet, "TOKEN_BRAKES_APPLY", enabled, raising=False)
        monkeypatch.setattr(admission_governor, "recorded_count", lambda: 4)
        decision = decide_admission(
            quota=UNREAD_QUOTA if metered else EXHAUSTED,
            machine=HEALTHY,
            signals=SupplementalAdmissionSignals(metered=MeteredSignal(fresh=True, parked=True) if metered else None),
        )

        assert decision.admit is not enabled
        assert decision.braked is enabled
        if enabled:
            assert decision.cause == ("metered-lane-parked" if metered else "weekly-quota")

    def test_token_brakes_default_to_off(self) -> None:
        assert getattr(runtime_facet, "TOKEN_BRAKES_APPLY", None) is False

    def test_measured_peril_refuses_whatever_the_machine_reads(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(runtime_facet, "TOKEN_BRAKES_APPLY", False, raising=False)
        monkeypatch.setattr(admission_governor, "recorded_count", lambda: 0)

        decision = decide_admission(quota=EXHAUSTED, machine=HEALTHY)

        assert not decision.admit
        assert decision.cause == "measured-host"

    @pytest.mark.parametrize("enabled", [False, True])
    def test_weekly_pace_scales_the_ceiling_only_with_token_brakes(
        self, monkeypatch: pytest.MonkeyPatch, *, enabled: bool
    ) -> None:
        monkeypatch.setattr(runtime_facet, "TOKEN_BRAKES_APPLY", enabled, raising=False)
        quota = QuotaSignal(
            fresh=True,
            all_accounts_exhausted=False,
            weekly_utilization=0.95,
            short_utilization=0.0,
            seconds_to_weekly_reset=WEEKLY_WINDOW_SECONDS,
        )

        ceiling = budget_capacity(quota, 4)

        if enabled:
            assert ceiling.pace == pytest.approx(0.05)
            assert ceiling.value == 1
        else:
            assert ceiling.pace is None
            assert ceiling.value == ceiling.physical > 1
