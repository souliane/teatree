"""Tests for the provision-smoke scanner.

Mirrors the shape of the architectural-review and scanning-news
scanners — cadence-driven, queues a single ``dogfood_smoke`` task per
tick when the cadence has elapsed, returns no signal when a prior task
is still in-flight.
"""

from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from teatree.config import UserSettings
from teatree.core.models import ScannerFault
from teatree.core.models.known_issue import KnownIssue
from teatree.core.models.session import Session
from teatree.core.models.task import Task
from teatree.core.models.ticket import Ticket
from teatree.loop.domain_jobs import _run_job
from teatree.loop.job_identity import _ScannerJob
from teatree.loop.scanners.provision_smoke import (
    DOGFOOD_SMOKE_PHASE,
    ProvisionSmokeScanner,
    build_provision_smoke_scanner,
)
from tests._db_failure import database_failure

TEST_OVERLAY_NAME = "t3-teatree"


def _scanner() -> ProvisionSmokeScanner:
    return ProvisionSmokeScanner(overlay_name=TEST_OVERLAY_NAME, skill="dogfooding")


def _last_smoke_task() -> Task | None:
    return (
        Task.objects.filter(
            ticket__overlay=TEST_OVERLAY_NAME,
            phase=DOGFOOD_SMOKE_PHASE,
        )
        .order_by("-id")
        .first()
    )


def _backdate_task(task: Task, *, hours: int) -> None:
    Session.objects.filter(pk=task.session_id).update(
        started_at=timezone.now() - timedelta(hours=hours),
    )


class ProvisionSmokeScannerTests(TestCase):
    def test_bootstrap_first_run_queues_task(self) -> None:
        signals = _scanner().scan()

        assert len(signals) == 1
        signal = signals[0]
        assert signal.kind == "dogfood_smoke.queued"
        assert signal.payload["overlay"] == TEST_OVERLAY_NAME
        assert signal.payload["phase"] == DOGFOOD_SMOKE_PHASE
        assert signal.payload["trigger"] == "bootstrap"

        task = _last_smoke_task()
        assert task is not None
        assert task.phase == DOGFOOD_SMOKE_PHASE
        assert task.status == Task.Status.PENDING

    def test_stale_timestamp_fires_smoke_again(self) -> None:
        """A prior completed run does not block the row's next fire."""
        _scanner().scan()
        prior = _last_smoke_task()
        assert prior is not None
        Task.objects.filter(pk=prior.pk).update(status=Task.Status.COMPLETED)
        _backdate_task(prior, hours=25)

        second = _scanner().scan()

        assert len(second) == 1
        assert second[0].payload["trigger"] == "cadence"
        new_task = _last_smoke_task()
        assert new_task is not None
        assert new_task.pk != prior.pk

    def test_pending_task_blocks_dupes_even_when_cadence_elapsed(self) -> None:
        """An in-flight PENDING task is the lock — no dupes regardless of cadence."""
        _scanner().scan()
        prior = _last_smoke_task()
        assert prior is not None
        _backdate_task(prior, hours=48)  # cadence WOULD trigger, but task is still PENDING

        second = _scanner().scan()

        assert [signal.kind for signal in second] == ["dogfood_smoke.not_due"]

    def test_claimed_task_blocks_dupes(self) -> None:
        """A CLAIMED (in-flight) task suppresses the next scan."""
        _scanner().scan()
        prior = _last_smoke_task()
        assert prior is not None
        Task.objects.filter(pk=prior.pk).update(status=Task.Status.CLAIMED)
        _backdate_task(prior, hours=48)

        assert [signal.kind for signal in _scanner().scan()] == ["dogfood_smoke.not_due"]

    def test_empty_overlay_name_returns_no_signal(self) -> None:
        """Defensive — an unconfigured overlay name produces no signal, no task."""
        scanner = ProvisionSmokeScanner(overlay_name="", skill="dogfooding")
        assert [signal.kind for signal in scanner.scan()] == ["dogfood_smoke.held"]
        assert _last_smoke_task() is None


class ProvisionSmokeHealthWriteFaultTests(TestCase):
    def test_a_locked_health_write_still_returns_the_retry_hold_and_records_no_fault(self) -> None:
        ticket = Ticket.objects.create(overlay=TEST_OVERLAY_NAME)
        session = Session.objects.create(overlay=TEST_OVERLAY_NAME, ticket=ticket, agent_id="a")
        task = Task.objects.create(ticket=ticket, session=session, phase=DOGFOOD_SMOKE_PHASE)
        Task.objects.filter(pk=task.pk).update(admitted_at=None)
        job = _ScannerJob(scanner=_scanner(), overlay="")

        with patch.object(KnownIssue.objects, "record_reactive", side_effect=database_failure()):
            _label, signals, error = _run_job(job)

        assert error == ""
        assert [signal.kind for signal in signals] == ["dogfood_smoke.held"]
        assert signals[0].payload["retry"] is True
        assert not ScannerFault.objects.exists()


class AcmeProvisionSmokeWiringTests(TestCase):
    """Confirm the tick-job builder reads core config + active overlay."""

    def _patched_settings(self, **overrides: object) -> UserSettings:
        return UserSettings(**overrides)

    def test_default_core_config_builds_scanner(self) -> None:
        from teatree.loop.global_scanner_factories import _dogfood_smoke_scanner

        with patch(
            "teatree.loop.global_scanner_factories.get_effective_settings",
            return_value=self._patched_settings(),
        ):
            scanner = _dogfood_smoke_scanner()

        assert scanner is not None


class ScannerProtocolTests(TestCase):
    def test_scanner_name_is_stable_for_dispatch_routing(self) -> None:
        """The scanner's ``name`` is the dispatch key — it must not drift."""
        scanner = ProvisionSmokeScanner(overlay_name=TEST_OVERLAY_NAME, skill="dogfooding")
        assert scanner.name == "provision_smoke"


class DefensiveModelLookupTests(TestCase):
    """Cover the shared PhaseCadence model-lookup helpers when Django returns no app.

    The dedupe / last-run / queue-task machinery now lives on
    :class:`teatree.loop.scanners.phase_cadence.PhaseCadence`; these tests pin
    the provision-smoke scanner's behaviour through that seam.
    """

    def test_queue_task_returns_none_when_ticket_model_is_missing(self) -> None:
        with patch("teatree.loop.scanners.phase_cadence._ticket_model", return_value=None):
            assert [signal.kind for signal in _scanner().scan()] == ["dogfood_smoke.held"]

    def test_queue_task_returns_none_when_session_model_is_missing(self) -> None:
        with patch("teatree.loop.scanners.phase_cadence._session_model", return_value=None):
            assert [signal.kind for signal in _scanner().scan()] == ["dogfood_smoke.held"]

    def test_short_circuits_cleanly_when_task_model_is_missing(self) -> None:
        scanner = _scanner()
        with patch("teatree.loop.scanners.phase_cadence._task_model", return_value=None):
            # The scanner short-circuits cleanly: no signal, no task queued.
            assert [signal.kind for signal in scanner.scan()] == ["dogfood_smoke.held"]
        assert _last_smoke_task() is None

    def test_queue_task_swallows_exceptions_and_returns_none(self) -> None:
        """If creating the task row raises, the scanner emits no signal."""
        scanner = _scanner()
        with patch.object(Task.objects, "create", side_effect=RuntimeError("db down")):
            signals = scanner.scan()
        assert [signal.kind for signal in signals] == ["dogfood_smoke.held"]
        # Nothing was committed by the failing transaction.
        assert _last_smoke_task() is None

    def test_model_probes_return_none_on_lookup_error(self) -> None:
        from django.apps import apps as django_apps

        from teatree.loop.scanners.phase_cadence import _session_model, _task_model, _ticket_model

        with patch.object(django_apps, "get_model", side_effect=LookupError):
            assert _ticket_model() is None
            assert _task_model() is None
            assert _session_model() is None


class OverlayAnchorCorrectionTests(TestCase):
    """When a placeholder ticket already exists under another overlay, it gets reassigned."""

    def test_existing_ticket_with_wrong_overlay_is_reassigned_to_target(self) -> None:
        """The scanner reuses a placeholder ticket and corrects ``overlay`` in place."""
        from teatree.core.models.ticket import Ticket

        # Seed a placeholder with the wrong overlay so the scanner has to
        # rewrite ``ticket.overlay`` (covers the `if ticket.overlay != ...`
        # branch).
        Ticket.objects.create(
            issue_url=f"dogfood-smoke://{TEST_OVERLAY_NAME}",
            overlay="some-other-overlay",
            role="author",
        )

        signals = _scanner().scan()
        assert len(signals) == 1
        # The ticket was updated to match the scanner's overlay anchor.
        reused = Ticket.objects.get(issue_url=f"dogfood-smoke://{TEST_OVERLAY_NAME}")
        assert reused.overlay == TEST_OVERLAY_NAME


class WiringFallbackTests(TestCase):
    """Cover the ``build_provision_smoke_scanner`` resolution branches."""

    def test_the_overlays_declared_target_is_honoured(self) -> None:
        scanner = build_provision_smoke_scanner(
            resolve_target=lambda: "pinned-overlay",
            resolve_core_owner=lambda: "t3-teatree",
        )
        assert scanner is not None
        assert scanner.overlay_name == "pinned-overlay"

    def test_anchors_on_the_core_owner_without_a_target(self) -> None:
        scanner = build_provision_smoke_scanner(resolve_target=lambda: "", resolve_core_owner=lambda: "core-owner")
        assert scanner is not None
        assert scanner.overlay_name == "core-owner"

    def test_is_not_built_without_a_target_or_a_core_owner(self) -> None:
        assert build_provision_smoke_scanner(resolve_target=lambda: "", resolve_core_owner=lambda: None) is None
