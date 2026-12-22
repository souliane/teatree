"""Scheduler meta-tests: budget skipping, tier filtering, lease, Slack cap downgrade."""

import datetime as dt
from collections.abc import Callable
from dataclasses import dataclass
from typing import ClassVar
from unittest.mock import MagicMock, patch

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.test import TestCase
from django.utils import timezone

from teatree.core.admission_pressure import MachineSignal
from teatree.core.models import SelfImproveFiring, Ticket
from teatree.loop.self_improve import (
    ActionRung,
    BudgetVerdict,
    DetectorReport,
    Tier,
    UnimplementedTierError,
    record_firing,
    run_tier,
)
from teatree.loop.self_improve.budget import DEFAULT_SPAWN_CAP, DEFAULT_SPAWN_CAP_WINDOW_SECONDS
from teatree.loop.self_improve.repair_first import OwnerAlertDelivery, OwnerWaitChannel
from teatree.loop.self_improve.schedule import DeliveryRoutes, detectors_for_tier, require_implemented_tier
from tests.teatree_core.gates._retired_core_registry import (
    CORE_OVERLAY,
    SUCCESSOR_OVERLAY,
    successor_registered_core_retired,
)


@dataclass(slots=True)
class _StubDetector:
    """Minimal stub detector for scheduler tests."""

    name: ClassVar[str] = "stub"
    tier: ClassVar[str] = "cheap"
    severity: ClassVar[str] = "warn"
    max_rung: ClassVar[str] = ActionRung.SLACK
    auto_fix: ClassVar[bool] = False

    detector_name: str = "stub_detector"
    state_value: str = "h1"
    kind: str = ""

    def detect(self) -> list[DetectorReport]:
        return [
            DetectorReport(
                detector=self.detector_name,
                dedup_key=f"{self.detector_name}::x",
                state_hash=self.state_value,
                severity="warn",
                max_rung=ActionRung.SLACK,
                summary="stub",
                payload={"slack_channel": "C0", "kind": self.kind},
            )
        ]

    def scan(self) -> list[object]:
        return []


class SchedulerMetaTests(TestCase):
    def test_budget_skip_short_circuits_scan(self) -> None:
        detector = _StubDetector()
        result = run_tier(
            Tier.CHEAP,
            detectors=[detector],
            budget=BudgetVerdict.skip("low_ram (used=92%)"),
        )
        assert result.skipped is True
        assert result.reports == []
        assert result.actions == []
        assert SelfImproveFiring.objects.count() == 0

    def test_implemented_tiers_resolve_to_the_shipped_detectors(self) -> None:
        assert len(detectors_for_tier(Tier.CHEAP)) == 7
        assert len(detectors_for_tier(Tier.ALL)) == 7

    def test_unbuilt_tier_is_refused_naming_what_is_missing(self) -> None:
        for tier in (Tier.MEDIUM, Tier.EXPENSIVE):
            with pytest.raises(UnimplementedTierError) as exc:
                detectors_for_tier(tier)
            message = str(exc.value)
            assert tier in message
            assert "no detectors" in message
            assert "forgotten_merge" in message

    def test_require_implemented_tier_is_the_shared_refusal_seam(self) -> None:
        assert require_implemented_tier(Tier.CHEAP) is None
        assert require_implemented_tier(Tier.ALL) is None
        with pytest.raises(UnimplementedTierError):
            require_implemented_tier(Tier.MEDIUM)

    def test_unknown_tier_is_refused_not_silently_empty(self) -> None:
        with pytest.raises(UnimplementedTierError) as exc:
            detectors_for_tier("phase-99-future")
        assert "phase-99-future" in str(exc.value)

    def test_run_tier_refuses_an_unbuilt_tier_instead_of_reporting_success(self) -> None:
        with pytest.raises(UnimplementedTierError):
            run_tier(Tier.MEDIUM, budget=BudgetVerdict.allow())

    def test_a_red_budget_does_not_mask_the_unbuilt_tier_refusal(self) -> None:
        with pytest.raises(UnimplementedTierError):
            run_tier(Tier.EXPENSIVE, budget=BudgetVerdict.skip("low_ram (used=92%)"))

    def test_tier_runs_all_detectors_then_advances_ladder(self) -> None:
        detector = _StubDetector()
        result = run_tier(
            Tier.CHEAP,
            detectors=[detector],
            budget=BudgetVerdict.allow(),
        )
        assert result.skipped is False
        assert len(result.reports) == 1
        assert len(result.actions) == 1
        assert result.actions[0].rung == ActionRung.STATUSLINE

    def test_slack_rate_cap_downgrade_through_scheduler(self) -> None:
        # Seed a prior slack firing in the cap window.
        seed = DetectorReport(
            detector="other",
            dedup_key="other::y",
            state_hash="seed",
            severity="error",
            max_rung=ActionRung.SLACK,
            summary="seed",
        )
        record_firing(seed, action=ActionRung.SLACK)
        # Force-escalate the stub detector to slack rung by pre-recording
        # a statusline-rung firing, then run the tier with a different
        # state_hash.
        ladder_first = DetectorReport(
            detector="stub_detector",
            dedup_key="stub_detector::x",
            state_hash="h0",
            severity="warn",
            max_rung=ActionRung.SLACK,
            summary="seed",
        )
        record_firing(ladder_first, action=ActionRung.STATUSLINE)
        detector = _StubDetector(state_value="h1", kind="ram_probe_inert")  # different state_hash ⇒ escalate
        messaging = MagicMock()
        result = run_tier(
            Tier.CHEAP,
            detectors=[detector],
            delivery=DeliveryRoutes(messaging=messaging),
            budget=BudgetVerdict.allow(),
        )
        # Slack cap hit ⇒ downgrade.
        assert len(result.actions) == 1
        assert result.actions[0].rung == ActionRung.STATUSLINE
        assert result.actions[0].slack_capped is True
        messaging.post_message.assert_not_called()

    def test_lease_contention_simulated_by_skipping_run(self) -> None:
        """A skipped budget verdict mirrors the lease-contention skip path.

        Both shapes return ``skipped=True`` with no DB writes — the
        mgmt command's lease-acquire check returns early via the same
        contract.
        """
        detector = _StubDetector()
        result = run_tier(
            Tier.CHEAP,
            detectors=[detector],
            budget=BudgetVerdict.skip("another self-improve cycle is already running"),
        )
        assert result.skipped is True
        assert SelfImproveFiring.objects.count() == 0


class _CountingDetector:
    """Used to verify the scheduler iterates each detector exactly once."""

    name: ClassVar[str] = "counting"
    tier: ClassVar[str] = "cheap"
    severity: ClassVar[str] = "info"
    max_rung: ClassVar[str] = ActionRung.STATUSLINE
    auto_fix: ClassVar[bool] = False

    def __init__(self) -> None:
        self.scan_count = 0

    def detect(self) -> list[DetectorReport]:
        self.scan_count += 1
        return []

    def scan(self) -> list[object]:
        return []


class SchedulerIterationTests(TestCase):
    def test_each_detector_invoked_once(self) -> None:
        a = _CountingDetector()
        b = _CountingDetector()
        run_tier(Tier.CHEAP, detectors=[a, b], budget=BudgetVerdict.allow())
        assert a.scan_count == 1
        assert b.scan_count == 1


class _RaisingDetector(_CountingDetector):
    name: ClassVar[str] = "raising"

    def detect(self) -> list[DetectorReport]:
        message = "source blew up"
        raise RuntimeError(message)


class SchedulerDetectorIsolationTests(TestCase):
    def test_invalid_detector_configuration_does_not_abort_later_detectors_or_owner_sweep(self) -> None:
        sweeps: list[str] = []
        after = _StubDetector(detector_name="after_invalid_configuration")
        channel = OwnerWaitChannel(
            deliver=lambda text, key: OwnerAlertDelivery(sent=True),
            quiet_now=lambda: sweeps.append("swept") or True,
            wait=dt.timedelta(minutes=60),
        )
        with (
            patch.object(_RaisingDetector, "detect", side_effect=ImproperlyConfigured("missing overlay")),
            self.assertLogs("teatree.loop.self_improve.schedule", level="ERROR"),
        ):
            result = run_tier(
                Tier.CHEAP,
                detectors=[_RaisingDetector(), after],
                budget=BudgetVerdict.allow(),
                delivery=DeliveryRoutes(owner_wait=channel),
            )

        assert result.degraded_scans == [("raising", "detector_raised")]
        assert [report.detector for report in result.reports] == ["after_invalid_configuration"]
        assert sweeps == ["swept"]

    def test_a_raising_detector_is_degraded_and_later_detectors_and_the_owner_sweep_still_run(self) -> None:
        sweeps: list[str] = []

        def quiet_now() -> bool:
            sweeps.append("swept")
            return True

        channel = OwnerWaitChannel(
            deliver=lambda text, key: OwnerAlertDelivery(sent=True), quiet_now=quiet_now, wait=dt.timedelta(minutes=60)
        )
        after = _StubDetector(detector_name="after_the_raise")

        with self.assertLogs("teatree.loop.self_improve.schedule", level="ERROR"):
            result = run_tier(
                Tier.CHEAP,
                detectors=[_RaisingDetector(), after],
                budget=BudgetVerdict.allow(),
                delivery=DeliveryRoutes(owner_wait=channel),
            )

        assert result.degraded_scans == [("raising", "detector_raised")]
        assert [report.detector for report in result.reports] == ["after_the_raise"]
        assert sweeps == ["swept"]


@dataclass(slots=True)
class _StubWithRerender:
    """A detector that emits one report and carries its own ``rerender`` self-heal."""

    name: ClassVar[str] = "stub_rerender"
    tier: ClassVar[str] = "cheap"
    severity: ClassVar[str] = "info"
    max_rung: ClassVar[str] = ActionRung.STATUSLINE
    auto_fix: ClassVar[bool] = True

    rerender: object = None

    def detect(self) -> list[DetectorReport]:
        return [
            DetectorReport(
                detector="stub_rerender",
                dedup_key="stub_rerender::x",
                state_hash="h1",
                severity="info",
                max_rung=ActionRung.STATUSLINE,
                summary="stub",
                auto_fix=True,
            )
        ]

    def scan(self) -> list[object]:
        return []


class SchedulerAutoFixAdapterTests(TestCase):
    """``_detector_auto_fix`` adapts a detector's own ``rerender`` into the ladder callable."""

    def test_adapter_routes_a_detectors_own_rerender(self) -> None:
        from teatree.loop.self_improve.detectors import StaleStatuslineEntryDetector
        from teatree.loop.self_improve.schedule import _detector_auto_fix

        rerender = MagicMock()
        adapted = _detector_auto_fix(StaleStatuslineEntryDetector(rerender=rerender))

        assert adapted is not None
        adapted(object())
        rerender.assert_called_once()

    def test_adapter_returns_none_for_a_detector_without_rerender(self) -> None:
        from teatree.loop.self_improve.detectors import DispatchGapDetector
        from teatree.loop.self_improve.schedule import _detector_auto_fix

        assert _detector_auto_fix(DispatchGapDetector()) is None

    def test_run_tier_routes_per_detector_rerender_when_no_global_callable(self) -> None:
        """Without a global ``auto_fix_callable``, the ladder gets the detector's own rerender.

        The fallback for a directly-constructed detector with no injected seam.
        The dedicated ``loop_self_improve`` slot injects the real seam as the
        global callable instead — covered by
        ``test_explicit_global_callable_wins_over_per_detector``.
        """
        from teatree.loop.self_improve import schedule

        captured: dict[str, Callable[[DetectorReport], None] | None] = {}

        def _fake_ladder(
            report: DetectorReport,
            *,
            overlay_name: str | None = None,
            messaging: object = None,
            owner_alert: object = None,
            auto_fix_callable: Callable[[DetectorReport], None] | None = None,
        ) -> None:
            captured["callable"] = auto_fix_callable

        rerender = MagicMock()
        detector = _StubWithRerender(rerender=rerender)
        with patch.object(schedule, "run_action_ladder", _fake_ladder):
            run_tier(Tier.CHEAP, detectors=[detector], budget=BudgetVerdict.allow())

        routed = captured["callable"]
        assert routed is not None
        routed(object())
        rerender.assert_called_once()

    def test_explicit_global_callable_wins_over_per_detector(self) -> None:
        """An injected global ``auto_fix_callable`` takes precedence over the adapter."""
        from teatree.loop.self_improve import schedule

        captured: dict[str, object] = {}

        def _fake_ladder(
            report: DetectorReport,
            *,
            overlay_name: str | None = None,
            messaging: object = None,
            owner_alert: object = None,
            auto_fix_callable: object = None,
        ) -> None:
            captured["callable"] = auto_fix_callable

        sentinel = MagicMock()
        detector = _StubWithRerender(rerender=MagicMock())
        with patch.object(schedule, "run_action_ladder", _fake_ladder):
            run_tier(Tier.CHEAP, detectors=[detector], budget=BudgetVerdict.allow(), auto_fix_callable=sentinel)

        assert captured["callable"] is sentinel


class TheSpawnCapTripsOnRealFirings(TestCase):
    """The guard fires from the DB, not from a sample only a test supplies.

    Every production call site left ``recent_self_improve_spawns`` at its default,
    so the cap could never trip however many cycles a box had already run.
    """

    @staticmethod
    def _fire(count: int) -> None:
        for index in range(count):
            SelfImproveFiring.objects.create(detector="d", dedup_key=f"k{index}", state_hash="h", severity="info")

    def _run_with_ample_ram(self) -> object:
        with (
            patch(
                "teatree.loop.self_improve.budget._read_machine_signal",
                return_value=MachineSignal(cores=8, load1=1.0, ram_available_gb=8.0),
            ),
            patch("teatree.loop.self_improve.budget.read_disk_used_percent", return_value=10.0),
        ):
            return run_tier(Tier.CHEAP, detectors=[_StubDetector()])

    def test_a_box_at_the_cap_skips_the_cycle(self) -> None:
        self._fire(DEFAULT_SPAWN_CAP)

        result = self._run_with_ample_ram()

        assert result.skipped is True
        assert "spawn_cap" in result.budget.reason

    def test_a_box_below_the_cap_runs(self) -> None:
        self._fire(DEFAULT_SPAWN_CAP - 1)

        result = self._run_with_ample_ram()

        assert result.skipped is False

    def test_firings_older_than_the_window_do_not_count(self) -> None:
        self._fire(DEFAULT_SPAWN_CAP)
        SelfImproveFiring.objects.update(
            last_fired_at=timezone.now() - dt.timedelta(seconds=DEFAULT_SPAWN_CAP_WINDOW_SECONDS + 60)
        )

        result = self._run_with_ample_ram()

        assert result.skipped is False


class UnregisteredRepairOwnerTests(TestCase):
    def _linked_firing(self) -> tuple[_StubDetector, SelfImproveFiring]:
        detector = _StubDetector()
        firing = record_firing(detector.detect()[0], action=ActionRung.STATUSLINE)
        firing.ticket = Ticket.objects.create(overlay=CORE_OVERLAY)
        firing.save(update_fields=["ticket"])
        return detector, firing

    def test_an_owner_that_is_not_registered_is_refused_and_the_tier_continues(self) -> None:
        detector, firing = self._linked_firing()
        after = _CountingDetector()
        with successor_registered_core_retired():
            result = run_tier(
                Tier.CHEAP,
                detectors=[detector, after],
                budget=BudgetVerdict.allow(),
                delivery=DeliveryRoutes(overlay_name=SUCCESSOR_OVERLAY),
            )
        assert after.scan_count == 1
        assert len(result.degraded_scans) == 1
        assert "belongs to overlay" in result.degraded_scans[0][1]
        assert CORE_OVERLAY in result.degraded_scans[0][1]
        assert result.actions == []
        firing.refresh_from_db()
        assert firing.ticket.overlay == CORE_OVERLAY
