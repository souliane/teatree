"""The one admission-pressure scalar.

Brakes evaluated as independent ifs cannot be ordered, so nothing could say "degrade a
little" — only admit or refuse. The scalar's whole correctness argument is that ``1.0`` IS
each dimension's own watermark, which is what makes the HALT verdict a re-expression of the
quota brakes rather than a new opinion; the equivalence grid below is that proof.
"""

import pytest

from teatree.core.admission_pressure import (
    ADMISSION_PRESSURE_SHED_AT,
    BRAKE_PRECEDENCE,
    DEGRADE_AT,
    HALT_AT,
    PACE_DENY,
    RAM_RESUME_FLOOR_GB,
    SHORT_WINDOW_BRAKE,
    WEEKLY_WINDOW_BRAKE,
    AdmissionPressure,
    MeteredSignal,
    PressureBand,
    PressureComponent,
    QuotaSignal,
    admission_pressure,
    resume_ceiling_conflict,
    weekly_pace,
)
from teatree.utils.ram_scope import AGENT_WORKLOAD_FLOOR_ENV, RamHeadroom

_WEEK = 7 * 24 * 3600


def _quota(**kwargs: object) -> QuotaSignal:
    base: dict[str, object] = {
        "fresh": True,
        "all_accounts_exhausted": False,
        "weekly_utilization": 0.1,
        "short_utilization": 0.1,
        "seconds_to_weekly_reset": _WEEK * 0.5,
    }
    return QuotaSignal(**{**base, **kwargs})


def test_only_token_dimensions_are_ranked_as_causes() -> None:
    assert set(BRAKE_PRECEDENCE) == {*_QUOTA_COMPONENTS, "metered-lane-parked"}


def _at_pace_deny() -> QuotaSignal:
    """A quota whose pace is EXACTLY ``PACE_DENY`` — the boundary the fold moves.

    Both terms are dyadic (``1 - 0.9375`` is exact, as is ``0.625``) so the quotient
    rounds to the very double ``PACE_DENY`` names. The obvious spelling
    ``weekly_utilization=1.0 - PACE_DENY`` does NOT reach the boundary: it lands a
    half-ulp under it and the old brake fires, which is not the case under test.
    """
    return _quota(weekly_utilization=0.9375, seconds_to_weekly_reset=_WEEK * 0.625)


def _named(pressure: AdmissionPressure, name: str) -> float:
    return next(component.value for component in pressure.components if component.name == name)


# The quota brake predicates, frozen here as the oracle the scalar must reproduce, not paraphrased:
# a paraphrase would prove the paraphrase.
def _old_quota_brake(quota: QuotaSignal) -> str:
    if not quota.fresh:
        return ""
    if quota.all_accounts_exhausted:
        return "every account is quota-exhausted — retrying into a rate limit is pure burn"
    if quota.weekly_utilization >= WEEKLY_WINDOW_BRAKE:
        return f"weekly window spent ({quota.weekly_utilization:.0%}) — no budget left to admit against"
    if quota.short_utilization >= SHORT_WINDOW_BRAKE:
        return f"5h window spent ({quota.short_utilization:.0%}) — a hard rate limit is imminent"
    if weekly_pace(quota) < PACE_DENY:
        return f"weekly burn outruns the reset (pace {weekly_pace(quota):.2f}) — pacing to the window"
    return ""


def _old_quota_denies(quota: QuotaSignal) -> bool:
    return bool(_old_quota_brake(quota))


class TestComponentNormalization:
    """Each dimension reads 1.0 at exactly the watermark its old brake denied on."""

    def test_weekly_quota_reaches_one_at_the_brake(self) -> None:
        at = admission_pressure(quota=_quota(weekly_utilization=WEEKLY_WINDOW_BRAKE))
        assert _named(at, "weekly-quota") == pytest.approx(1.0)
        under = admission_pressure(quota=_quota(weekly_utilization=WEEKLY_WINDOW_BRAKE - 0.01))
        assert _named(under, "weekly-quota") < 1.0

    def test_short_quota_reaches_one_at_the_brake(self) -> None:
        at = admission_pressure(quota=_quota(short_utilization=SHORT_WINDOW_BRAKE))
        assert _named(at, "5h-quota") == pytest.approx(1.0)

    def test_exhaustion_is_a_flat_one(self) -> None:
        at = admission_pressure(quota=_quota(all_accounts_exhausted=True))
        assert _named(at, "accounts-exhausted") == pytest.approx(1.0)
        assert at.band is PressureBand.HALT

    def test_pace_reaches_one_at_the_deny_floor(self) -> None:
        assert weekly_pace(_at_pace_deny()) == PACE_DENY
        assert _named(admission_pressure(quota=_at_pace_deny()), "weekly-pace") == pytest.approx(1.0)

    def test_a_component_never_reads_below_zero(self) -> None:
        """An over-provisioned window is inert, never a negative that drags the max down."""
        roomy = admission_pressure(quota=_quota(weekly_utilization=0.0, seconds_to_weekly_reset=_WEEK))
        assert _named(roomy, "weekly-pace") == pytest.approx(0.0)


class TestHaltEquivalence:
    """HALT reproduces the quota brakes exactly — the refactor proof."""

    @pytest.mark.parametrize("weekly", [0.0, 0.5, 0.9, 0.98, 0.99, 1.0])
    @pytest.mark.parametrize("short", [0.0, 0.5, 0.94, 0.95, 1.0])
    @pytest.mark.parametrize("exhausted", [False, True])
    def test_quota_grid(
        self,
        weekly: float,
        short: float,
        exhausted: bool,  # noqa: FBT001 — parametrized matrix dimension, not a flag arg.
    ) -> None:
        quota = _quota(weekly_utilization=weekly, short_utilization=short, all_accounts_exhausted=exhausted)
        pressure = admission_pressure(quota=quota)
        old = _old_quota_brake(quota)
        assert (pressure.band is PressureBand.HALT) is bool(old)
        if old:
            # The CAUSE too, not just the verdict: a refusal that renames itself is a
            # different refusal to whoever reads it.
            assert pressure.reason == old

    @pytest.mark.parametrize(
        ("causes", "expected"),
        [
            ([("5h-quota", 1.0), ("weekly-pace", 2.0)], "5h-quota"),
            ([("weekly-quota", 1.0), ("accounts-exhausted", 1.0)], "accounts-exhausted"),
            ([("weekly-pace", 1.0), ("metered-lane-parked", 3.0)], "weekly-pace"),
        ],
    )
    def test_halted_cause_ranking(self, causes: list[tuple[str, float]], expected: str) -> None:
        pressure = AdmissionPressure(tuple(PressureComponent(name, value, name) for name, value in causes))
        assert pressure.dominant is not None
        assert pressure.dominant.name == expected

    def test_an_exhausted_fleet_is_named_exhausted_not_its_collapsed_pace(self) -> None:
        """Precedence, not magnitude: exhaustion drives pace to zero, so max() would rename it."""
        spent = _quota(
            all_accounts_exhausted=True, weekly_utilization=1.0, short_utilization=1.0, seconds_to_weekly_reset=100.0
        )
        pressure = admission_pressure(quota=spent)
        assert _named(pressure, "weekly-pace") > _named(pressure, "accounts-exhausted")
        assert pressure.dominant is not None
        assert pressure.dominant.name == "accounts-exhausted"
        assert pressure.reason == _old_quota_brake(spent)

    def test_pace_boundary_is_the_one_deliberate_change(self) -> None:
        """Pace alone denied at ``< PACE_DENY``; the unified ``>= HALT_AT`` denies AT it.

        The other five dimensions already denied at ``>=`` their watermark. Folding
        them into one predicate makes pace agree, moving in the conservative
        direction on a measure-zero boundary.
        """
        assert _old_quota_denies(_at_pace_deny()) is False
        assert admission_pressure(quota=_at_pace_deny()).band is PressureBand.HALT


class TestUnknownNeverBrakes:
    def test_a_stale_quota_contributes_no_component(self) -> None:
        pressure = admission_pressure(quota=_quota(fresh=False, weekly_utilization=1.0))
        assert pressure.components == ()
        assert pressure.band is PressureBand.FULL

    def test_nothing_readable_is_zero_pressure_with_no_dominant(self) -> None:
        blind = admission_pressure(quota=_quota(fresh=False))
        assert blind.value == pytest.approx(0.0)
        assert blind.dominant is None
        assert blind.band is PressureBand.FULL
        assert blind.reason == ""


class TestBands:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            (0.0, PressureBand.FULL),
            (0.69, PressureBand.FULL),
            (DEGRADE_AT, PressureBand.DEGRADED),
            (0.89, PressureBand.DEGRADED),
            (ADMISSION_PRESSURE_SHED_AT, PressureBand.SHED),
            (0.99, PressureBand.SHED),
            (HALT_AT, PressureBand.HALT),
            (3.0, PressureBand.HALT),
        ],
    )
    def test_thresholds(self, value: float, expected: PressureBand) -> None:
        assert PressureBand.for_value(value, shed_at=ADMISSION_PRESSURE_SHED_AT) is expected

    def test_the_dominant_component_names_the_reason(self) -> None:
        # A near-spent window whose reset is imminent: pace is fine (the little that is
        # left lasts the little that remains), so the SPEND itself is the worst dimension.
        spent = _quota(weekly_utilization=0.98, seconds_to_weekly_reset=_WEEK * 0.02)
        pressure = admission_pressure(quota=spent)
        assert pressure.dominant is not None
        assert pressure.dominant.name == "weekly-quota"
        assert "weekly window" in pressure.reason
        assert pressure.band is PressureBand.SHED

    def test_a_long_runway_makes_the_burn_rate_the_worst_dimension_not_the_spend(self) -> None:
        """Same 98% spend, half a week to go: what is wrong is the BURN RATE, and it says so."""
        pressure = admission_pressure(quota=_quota(weekly_utilization=0.98))
        assert pressure.dominant is not None
        assert pressure.dominant.name == "weekly-pace"

    def test_the_value_is_the_worst_dimension(self) -> None:
        pressure = admission_pressure(quota=_quota(weekly_utilization=0.5))
        assert pressure.value == pytest.approx(max(component.value for component in pressure.components))


class TestShedAtCollapse:
    def test_one_collapses_shed_into_halt(self) -> None:
        for value in (0.9, 0.95, 0.999):
            assert PressureBand.for_value(value, shed_at=1.0) is PressureBand.DEGRADED


class TestTheRefusalNamesAnImpossibleCeiling:
    """A cap at/under the RESUME floor is a one-way door, and the refusal has to say so.

    A braked governor holds itself to :data:`RAM_RESUME_FLOOR_GB`, so a cgroup capped at or
    below it can never re-admit — unsatisfiable with the container EMPTY. "3.5 GB
    available at/under the 6 GB watermark" is a sentence indistinguishable from back-pressure someone can wait out.
    The predicate takes a SCOPE-QUALIFIED cap — ``None`` for a cgroup whose reading does
    not govern — so it needs no lower bound of its own. Restating the scope test's floor
    here instead would be wrong: that floor is operator-overridable, so a lowered
    override made a small cap box-scoped and permanently braked while a restated DEFAULT
    silently declined to name it.
    """

    def test_a_box_scoped_cap_under_the_resume_floor_is_always_named(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The invariant, swept across floor overrides: governing and unreachable is NAMED.

        RED without the fix at ``floor="2"``, cap 3.0 — box-scoped (so the cgroup arithmetic
        governs and the lane is braked forever) AND unnamed, because the predicate's
        restated lower bound was the DEFAULT floor rather than the effective one.
        """
        named, unnamed, out_of_scope = 0, 0, 0
        for floor in (None, "2", "4", "8"):
            if floor is None:
                monkeypatch.delenv(AGENT_WORKLOAD_FLOOR_ENV, raising=False)
            else:
                monkeypatch.setenv(AGENT_WORKLOAD_FLOOR_ENV, floor)
            for cap_gb in (1.0, 3.0, 3.999, 5.0, 6.0, 6.5, 18.0):
                headroom = RamHeadroom(available_mib=None, cgroup_limit_mib=int(cap_gb * 1024), host_available_mib=None)
                conflict = resume_ceiling_conflict(headroom.box_watermark_cap_gb)
                if not headroom.cgroup_is_box_scoped:
                    out_of_scope += 1
                    assert conflict is None, f"floor={floor} cap={cap_gb}: named a cap that does not govern"
                elif cap_gb <= RAM_RESUME_FLOOR_GB:
                    named += 1
                    assert conflict is not None, f"floor={floor} cap={cap_gb}: box-scoped, braked forever, SILENT"
                else:
                    unnamed += 1
                    assert conflict is None, f"floor={floor} cap={cap_gb}: named a cap above the resume floor"

        # Anti-vacuity: the sweep must actually visit all three branches, or the assertions
        # above are satisfied by never reaching them.
        assert named, "no box-scoped sub-floor cap was visited — the invariant is untested"
        assert unnamed, "no roomy cap was visited — the too-high control never fired"
        assert out_of_scope, "no out-of-scope cap was visited — the scope branch is untested"

    def test_a_cap_under_the_resume_floor_is_reported_as_impossible(self) -> None:
        conflict = resume_ceiling_conflict(5.0)
        assert conflict is not None
        assert "5" in conflict
        assert str(int(RAM_RESUME_FLOOR_GB)) in conflict

    def test_a_cap_exactly_at_the_resume_floor_is_still_impossible(self) -> None:
        assert resume_ceiling_conflict(RAM_RESUME_FLOOR_GB) is not None

    def test_a_roomy_cap_has_no_conflict(self) -> None:
        assert resume_ceiling_conflict(RAM_RESUME_FLOOR_GB + 4) is None

    def test_an_uncapped_or_out_of_scope_reading_has_no_conflict(self) -> None:
        assert resume_ceiling_conflict(None) is None


_QUOTA_COMPONENTS = ("accounts-exhausted", "weekly-quota", "5h-quota", "weekly-pace")


class TestTheMeteredDimension:
    """The metered lane's park state is a component like any other."""

    def test_a_parked_lane_halts(self) -> None:
        metered = MeteredSignal(fresh=True, parked=True, park_detail="the metered lane is parked")

        pressure = admission_pressure(quota=_quota(), metered=metered)

        assert pressure.band is PressureBand.HALT
        assert pressure.reason == "the metered lane is parked"

    def test_control_an_unread_metered_signal_contributes_no_component(self) -> None:
        pressure = admission_pressure(quota=_quota(), metered=MeteredSignal(fresh=False))

        assert {component.name for component in pressure.components} == {*_QUOTA_COMPONENTS}

    def test_control_an_absent_metered_signal_is_byte_identical_to_before(self) -> None:
        without = admission_pressure(quota=_quota())
        unread = admission_pressure(quota=_quota(), metered=MeteredSignal(fresh=False))

        assert without.components == unread.components
