from unittest.mock import MagicMock, patch

from django.core.exceptions import ImproperlyConfigured
from django.test import TestCase

from teatree.cli.doctor.checks_stale_retro_recorded import check_stale_retro_recorded
from teatree.core.backend_factory import OverlayBackends
from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.intake.budget import read_intake_budget
from teatree.core.models import ImplementedIssueMarker, Ticket
from teatree.core.overlay_loader import get_overlay
from teatree.loop.domain_optional_scanner_jobs import _issue_implementer_jobs_for_overlay
from teatree.loop.scanners.issue_intake import IssueIntakeScanner
from teatree.loop.tick_recovery import _reap_stale_task_claims
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.started_tickets.intake import ParkedTickets
from teatree.started_tickets.intake_notice import IntakeNoticeScanner

_ROUNDS = "factory_started_ticket_rounds"
_ISSUE_URL = "https://gitlab.com/example-group/tooling/billingapi/-/issues/1"


class TestTheRecoveryChainChasesEveryStartedTicket(TestCase):
    def _run(self) -> tuple[MagicMock, MagicMock]:
        with (
            patch("teatree.started_tickets.sweep.run") as overlay_sweep,
            patch("teatree.loop.stuck_ticket_redispatch.redispatch_stuck_tickets") as core_sweep,
        ):
            _reap_stale_task_claims()
        return overlay_sweep, core_sweep

    def test_the_overlay_sweep_runs_in_place_of_cores(self) -> None:
        overlay_sweep, core_sweep = self._run()

        overlay_sweep.assert_called_once_with()
        core_sweep.assert_not_called()

    def test_without_the_hook_cores_sweep_runs(self) -> None:
        with patch.object(get_overlay(FACTORY_OVERLAY), "stuck_ticket_sweep", None):
            overlay_sweep, core_sweep = self._run()

        core_sweep.assert_called_once_with()
        overlay_sweep.assert_not_called()


def _scanner(overlay: str, *, max_concurrent: int = 0) -> IssueIntakeScanner:
    return IssueIntakeScanner(host=MagicMock(spec=CodeHostBackend), overlay_name=overlay, max_concurrent=max_concurrent)


def _exhausted(overlay: str) -> bool:
    with patch("teatree.started_tickets.intake.started_work_holds_intake", return_value="a ticket is idle"):
        return _scanner(overlay)._budget_exhausted()


class TestIntakeHoldsWhileAStartedTicketIsIdle(TestCase):
    def test_a_hold_stops_intake_even_with_no_concurrency_cap(self) -> None:
        assert _exhausted(FACTORY_OVERLAY) is True

    def test_the_hold_is_box_wide_not_per_overlay(self) -> None:
        assert _exhausted("t3-teatree") is True

    def test_without_the_hook_core_counts_in_flight_work_and_a_zero_cap_means_no_limit(self) -> None:
        with patch.object(get_overlay(FACTORY_OVERLAY), "intake_holds", None):
            assert _exhausted(FACTORY_OVERLAY) is False


class TestDoctorFailsOnAStartedTicketIdleWithoutAReason(TestCase):
    def _check(self, *, healthy: bool) -> bool:
        with patch("teatree.started_tickets.report.doctor_check", return_value=healthy):
            return check_stale_retro_recorded()

    def test_an_idle_ticket_fails_the_stale_retro_check(self) -> None:
        assert self._check(healthy=False) is False

    def test_a_healthy_report_keeps_it_passing(self) -> None:
        assert self._check(healthy=True) is True

    def test_without_the_hook_the_check_passes_whatever_the_report_says(self) -> None:
        with patch.object(get_overlay(FACTORY_OVERLAY), "doctor_checks", None):
            assert self._check(healthy=False) is True


def _implementer_scanners(name: str) -> list[type]:
    backend = OverlayBackends(name=name, hosts=(MagicMock(),), messaging=MagicMock(), identities=("the-owner",))
    intake = _scanner(name, max_concurrent=2)
    with patch("teatree.loop.domain_optional_scanner_jobs._issue_intake_scanner_for", return_value=intake):
        return [type(job.scanner) for job in _issue_implementer_jobs_for_overlay(backend)]


class TestTheIntakeTickAnnouncesItsHold(TestCase):
    def test_the_overlay_adds_its_notice_scanner_beside_the_intake_one(self) -> None:
        assert _implementer_scanners(FACTORY_OVERLAY) == [IssueIntakeScanner, IntakeNoticeScanner]

    def test_another_overlay_runs_the_intake_scanner_alone(self) -> None:
        assert _implementer_scanners("t3-another") == [IssueIntakeScanner]

    def test_without_the_hook_the_intake_scanner_runs_alone(self) -> None:
        with patch.object(get_overlay(FACTORY_OVERLAY), "intake_notice_scanners", None):
            assert _implementer_scanners(FACTORY_OVERLAY) == [IssueIntakeScanner]


def _holders(overlay: str) -> int:
    ImplementedIssueMarker.objects.create(
        issue_url=_ISSUE_URL, overlay=FACTORY_OVERLAY, state=ImplementedIssueMarker.State.DISPATCHED
    )
    parked = ParkedTickets(issue_urls=frozenset({_ISSUE_URL}))
    with patch("teatree.started_tickets.intake.parked_tickets", return_value=parked):
        return read_intake_budget(overlay, 3).in_flight


class TestTheIntakeBudgetHoldsNoSlotForATicketWaitingOnAPerson(TestCase):
    def test_a_claim_of_a_parked_ticket_fills_no_slot(self) -> None:
        assert _holders(FACTORY_OVERLAY) == 0

    def test_the_every_overlay_reading_leaves_it_out_too(self) -> None:
        assert _holders("") == 0

    def test_without_the_hook_the_claim_fills_a_slot(self) -> None:
        with patch.object(get_overlay(FACTORY_OVERLAY), "unparked_holders", None):
            assert _holders(FACTORY_OVERLAY) == 1


def _extra(overlay: str) -> dict:
    ticket = Ticket(overlay=overlay, extra={_ROUNDS: [{"phase": "planning", "anchor_pk": 1, "at": "t"}]})
    return dict(ticket._extra())


class TestStartedTicketHistorySurvivesCoreExtraValidation(TestCase):
    def test_the_history_key_is_kept(self) -> None:
        assert _ROUNDS in _extra(FACTORY_OVERLAY)

    def test_the_history_key_is_kept_whatever_overlay_the_ticket_names(self) -> None:
        assert _ROUNDS in _extra("t3-teatree")
        assert _ROUNDS in _extra("")

    def test_without_the_hook_core_strips_it(self) -> None:
        with patch.object(get_overlay(FACTORY_OVERLAY), "validated_extra", None):
            assert _ROUNDS not in _extra(FACTORY_OVERLAY)


UNREADABLE_REGISTRIES = [ImproperlyConfigured("broken")]


def _registry_failing(error: Exception):
    return patch("teatree.core.overlay_loader.get_all_overlays", side_effect=error)


class TestAnUnreadableRegistryLeavesTheSweepsAndChecksToCore(TestCase):
    def test_the_recovery_chain_runs_cores_sweep_and_raises_nothing(self) -> None:
        for error in UNREADABLE_REGISTRIES:
            with self.subTest(type(error).__name__), _registry_failing(error):
                overlay_sweep, core_sweep = TestTheRecoveryChainChasesEveryStartedTicket._run(self)

            core_sweep.assert_called_once_with()
            overlay_sweep.assert_not_called()

    def test_the_doctor_check_passes_and_raises_nothing(self) -> None:
        for error in UNREADABLE_REGISTRIES:
            with self.subTest(type(error).__name__), _registry_failing(error):
                assert check_stale_retro_recorded() is True

    def test_the_intake_budget_counts_every_claim_as_core_does(self) -> None:
        ImplementedIssueMarker.objects.create(
            issue_url=_ISSUE_URL, overlay=FACTORY_OVERLAY, state=ImplementedIssueMarker.State.DISPATCHED
        )
        parked = ParkedTickets(issue_urls=frozenset({_ISSUE_URL}))
        for error in UNREADABLE_REGISTRIES:
            with (
                self.subTest(type(error).__name__),
                patch("teatree.started_tickets.intake.parked_tickets", return_value=parked),
                _registry_failing(error),
            ):
                assert read_intake_budget(FACTORY_OVERLAY, 3).in_flight == 1
