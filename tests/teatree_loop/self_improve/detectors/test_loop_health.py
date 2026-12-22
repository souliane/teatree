import datetime as dt
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from teatree.core.models import ScannerFault, SelfImproveFiring, Ticket
from teatree.loop.self_improve import ActionRung, BudgetVerdict, Tier, run_tier
from teatree.loop.self_improve.detectors.loop_health import LoopHealthDetector
from teatree.loop.self_improve.schedule import DeliveryRoutes
from teatree.loops.loop_staleness import Admission, DeadlinedLoop, LoopHealth, StaleLoop


def _reading(
    *,
    stale: bool = False,
    deadlined: bool = False,
    driverless: bool = False,
    fleet_admits: bool = True,
    considered: int = 2,
) -> LoopHealth:
    return LoopHealth(
        admission=Admission(mode="present", source="test", admitted=(), admitted_total=1),
        stale=(StaleLoop(name="dispatch", cadence_seconds=60, age_seconds=500, ever_ran=True, suppressed=False),)
        if stale
        else (),
        considered=considered,
        driverless=("orphan",) if driverless else (),
        fleet_admits=fleet_admits,
        deadlined=(DeadlinedLoop(name="review", kills=2, deadline_seconds=30, backoff_seconds=60),)
        if deadlined
        else (),
    )


class LoopHealthDetectorTests(TestCase):
    def test_missing_reader_is_incomplete_and_does_not_close_loop_incident(self) -> None:
        detector = LoopHealthDetector(read_health=lambda _now: _reading(stale=True))
        run_tier(
            Tier.CHEAP,
            detectors=[detector],
            budget=BudgetVerdict.allow(),
            delivery=DeliveryRoutes(overlay_name="t3-teatree"),
        )
        unknown = LoopHealthDetector().detect_checked()
        assert unknown.complete is False
        assert unknown.reason == "loop_health_unavailable"
        run_tier(Tier.CHEAP, detectors=[LoopHealthDetector()], budget=BudgetVerdict.allow())
        assert SelfImproveFiring.objects.filter(detector="loop_health", resolved_at__isnull=True).exists()

    def test_loop_categories_open_tickets_and_clean_reading_resolves(self) -> None:
        reading = _reading(stale=True, deadlined=True, driverless=True)
        detector = LoopHealthDetector(read_health=lambda _now: reading)
        result = run_tier(
            Tier.CHEAP,
            detectors=[detector],
            budget=BudgetVerdict.allow(),
            delivery=DeliveryRoutes(overlay_name="t3-teatree"),
        )
        assert len(result.actions) == 3
        assert all(action.rung == ActionRung.TICKET and action.firing.ticket is not None for action in result.actions)
        clean = LoopHealthDetector(read_health=lambda _now: _reading())
        run_tier(Tier.CHEAP, detectors=[clean], budget=BudgetVerdict.allow())
        assert SelfImproveFiring.objects.filter(detector=detector.name, resolved_at__isnull=True).count() == 0

    def test_unreadable_reader_keeps_loop_firing_open_but_scans_scanner_faults(self) -> None:
        detector = LoopHealthDetector(read_health=lambda _now: _reading(stale=True))
        run_tier(
            Tier.CHEAP,
            detectors=[detector],
            budget=BudgetVerdict.allow(),
            delivery=DeliveryRoutes(overlay_name="t3-teatree"),
        )
        ScannerFault.objects.record_failure("scanner[overlay]", "auth", "denied")
        scanner_seen = run_tier(
            Tier.CHEAP,
            detectors=[LoopHealthDetector(read_health=lambda _now: _reading(stale=True))],
            budget=BudgetVerdict.allow(),
            delivery=DeliveryRoutes(overlay_name="t3-teatree"),
        )
        assert any("scanner[overlay]" in report.payload.get("scanners", ()) for report in scanner_seen.reports)
        ScannerFault.objects.heal("scanner[overlay]")

        def unreadable(_now: dt.datetime) -> LoopHealth:
            raise OSError

        result = run_tier(
            Tier.CHEAP,
            detectors=[LoopHealthDetector(read_health=unreadable)],
            budget=BudgetVerdict.allow(),
            delivery=DeliveryRoutes(overlay_name="t3-teatree"),
        )
        assert result.degraded_scans == [("loop_health", "loop_health_unreadable")]
        assert not any("scanner[overlay]" in report.payload.get("scanners", ()) for report in result.reports)
        assert SelfImproveFiring.objects.filter(
            detector="loop_health", dedup_key__contains="loop::", resolved_at__isnull=True
        ).exists()
        assert SelfImproveFiring.objects.filter(
            detector="loop_health", dedup_key__contains="cause::", resolved_at__isnull=False
        ).exists()

    def _scan_scanner_faults(self) -> None:
        run_tier(
            Tier.CHEAP,
            detectors=[LoopHealthDetector(read_health=lambda _now: _reading())],
            budget=BudgetVerdict.allow(),
            delivery=DeliveryRoutes(overlay_name="t3-teatree"),
        )

    def _scanner_firing(self) -> SelfImproveFiring:
        return SelfImproveFiring.objects.get(detector="loop_health", dedup_key__contains="cause::")

    def test_scanner_fault_that_heals_before_the_next_scan_opens_no_repair_ticket(self) -> None:
        ScannerFault.objects.record_failure("pr_sweep[t3-teatree]", "network", "HTTP 502: 502 Bad Gateway")
        self._scan_scanner_faults()
        ScannerFault.objects.heal("pr_sweep[t3-teatree]")
        self._scan_scanner_faults()

        assert Ticket.objects.count() == 0
        firing = self._scanner_firing()
        assert firing.resolved_at is not None
        assert firing.last_action == ActionRung.STATUSLINE

    def test_scanner_fault_still_open_at_the_second_scan_opens_exactly_one_repair_ticket(self) -> None:
        ScannerFault.objects.record_failure("pr_sweep[t3-teatree]", "auth", "denied")
        self._scan_scanner_faults()
        assert Ticket.objects.count() == 0

        self._scan_scanner_faults()
        assert Ticket.objects.count() == 1
        assert self._scanner_firing().last_action == ActionRung.TICKET

        self._scan_scanner_faults()
        assert Ticket.objects.count() == 1

    def test_scanner_fault_recurring_after_resolution_restarts_at_statusline(self) -> None:
        ScannerFault.objects.record_failure("pr_sweep[t3-teatree]", "auth", "denied")
        self._scan_scanner_faults()
        self._scan_scanner_faults()
        ScannerFault.objects.heal("pr_sweep[t3-teatree]")
        self._scan_scanner_faults()
        tickets_before_recurrence = Ticket.objects.count()
        assert self._scanner_firing().resolved_at is not None

        ScannerFault.objects.record_failure("pr_sweep[t3-teatree]", "auth", "denied")
        self._scan_scanner_faults()

        assert Ticket.objects.count() == tickets_before_recurrence
        firing = self._scanner_firing()
        assert firing.resolved_at is None
        assert firing.last_action == ActionRung.STATUSLINE

    def test_old_or_healed_scanner_faults_do_not_report_and_frozen_requires_admission(self) -> None:
        ScannerFault.objects.record_failure("old", "auth", "denied")
        ScannerFault.objects.filter(scanner="old").update(last_failed_at=timezone.now() - dt.timedelta(days=2))
        ScannerFault.objects.record_failure("healed", "auth", "denied")
        ScannerFault.objects.heal("healed")
        with patch("django.utils.timezone.now", return_value=timezone.now()):
            reports = LoopHealthDetector(read_health=lambda _now: _reading()).detect()
        assert reports == []
        frozen = LoopHealthDetector(read_health=lambda _now: _reading(stale=True, considered=1)).detect()
        assert any("frozen_fleet" in report.dedup_key for report in frozen)
        frozen = LoopHealthDetector(
            read_health=lambda _now: _reading(stale=True, considered=1, fleet_admits=False)
        ).detect()
        assert not any("frozen" in report.dedup_key for report in frozen)


_CAP = "no connect slot free within {wait} s, the cap is 4 at once"


class ScannerFaultsAreOneIncidentPerCauseTests(TestCase):
    def _scan(self) -> None:
        run_tier(
            Tier.CHEAP,
            detectors=[LoopHealthDetector(read_health=lambda _now: _reading())],
            budget=BudgetVerdict.allow(),
            delivery=DeliveryRoutes(overlay_name="t3-teatree"),
        )

    def _open(self) -> list[SelfImproveFiring]:
        return list(SelfImproveFiring.objects.filter(detector="loop_health", resolved_at__isnull=True))

    def test_three_scanners_failing_on_one_cause_open_one_ticket(self) -> None:
        for wait, scanner in enumerate(
            ("mr_triage[t3-teatree]", "pr_sweep[t3-teatree]", "approvals[t3-teatree]"), start=20
        ):
            ScannerFault.objects.record_failure(scanner, "network", _CAP.format(wait=wait))

        self._scan()
        self._scan()

        [firing] = self._open()
        assert "cause::" in firing.dedup_key
        assert Ticket.objects.count() == 1
        assert {"mr_triage[t3-teatree]", "pr_sweep[t3-teatree]", "approvals[t3-teatree]"} <= set(
            firing.payload["scanners"]
        )

    def test_two_causes_open_two_tickets(self) -> None:
        ScannerFault.objects.record_failure("mr_triage[t3-teatree]", "network", _CAP.format(wait=30))
        ScannerFault.objects.record_failure("pr_sweep[t3-teatree]", "auth", "denied")

        self._scan()
        self._scan()

        assert len(self._open()) == 2
        assert Ticket.objects.count() == 2

    def test_a_ticket_open_under_the_per_scanner_key_is_kept_and_no_second_one_is_filed(self) -> None:
        legacy = "loop_health::scanner::mr_triage[t3-teatree]"
        ticket = Ticket.objects.create(overlay="t3-teatree", short_description="Self-improve: loop_health")
        SelfImproveFiring.objects.create(
            detector="loop_health",
            dedup_key=legacy,
            state_hash="old",
            severity="error",
            last_action=ActionRung.TICKET,
            ticket=ticket,
        )
        for scanner in ("mr_triage[t3-teatree]", "pr_sweep[t3-teatree]"):
            ScannerFault.objects.record_failure(scanner, "network", _CAP.format(wait=30))

        self._scan()
        self._scan()

        [firing] = self._open()
        assert firing.dedup_key == legacy
        assert firing.ticket == ticket
        assert Ticket.objects.count() == 1
