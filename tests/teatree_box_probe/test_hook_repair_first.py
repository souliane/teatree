import os
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.core.exceptions import ImproperlyConfigured
from django.test import TestCase
from django.utils import timezone

from teatree.box_probe.forge_reach_record import DIRECTORY_ENV
from teatree.core.models import Loop, ScannerFault
from teatree.core.overlay_loader import get_overlay
from teatree.loop.domain_jobs import _record_scanner_fault, _run_job
from teatree.loop.job_identity import _ScannerJob
from teatree.loop.self_improve.detectors.loop_health import LoopHealthDetector
from teatree.loop.self_improve.schedule import Tier, detectors_for_tier
from teatree.ops.models import ScannerFaultOutage
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.types import ScannerError, ScannerErrorClass
from tests._forge_reach_kit import write_gitlab_outage

_CONNECT_FAULT = "[Errno 101] Network is unreachable"


class _ConfirmedOutage(TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        record = Path(directory.name) / "forge-reach"
        self.enterContext(patch.dict(os.environ, {DIRECTORY_ENV: str(record)}))
        Loop.objects.update(last_run_at=timezone.now())
        write_gitlab_outage(record)

    def without_hook(self):
        return patch.object(get_overlay(FACTORY_OVERLAY), "incidents", None)


class _FailingScanner:
    name = "factory_presence"

    def scan(self) -> list[object]:
        raise ScannerError(scanner=self.name, error_class=ScannerErrorClass.NETWORK, detail=_CONNECT_FAULT)


class TestAFailingScannerIsRecordedAndAConfirmedOutageSilencesItsMessage(_ConfirmedOutage):
    def _messages_sent(self) -> int:
        with patch("teatree.loop.scanner_error_notice.notify_with_fallback") as notify:
            _run_job(_ScannerJob(scanner=_FailingScanner(), overlay=""))
        return notify.call_count

    def test_no_per_scanner_message_is_sent_while_the_probe_confirms_the_outage(self) -> None:
        assert self._messages_sent() == 0

    def test_the_failure_is_recorded_all_the_same(self) -> None:
        self._messages_sent()

        assert ScannerFault.objects.get().error_class == "network"

    def test_without_the_hook_core_sends_its_message(self) -> None:
        with self.without_hook():
            assert self._messages_sent() == 1


class TestAFailureIsJudgedAgainstTheOutageWhenItIsRecorded(_ConfirmedOutage):
    def _run_the_failing_scanner(self) -> None:
        with patch("teatree.loop.scanner_error_notice.notify_with_fallback"):
            _run_job(_ScannerJob(scanner=_FailingScanner(), overlay=""))

    def test_a_failure_the_outage_explains_keeps_its_verdict(self) -> None:
        self._run_the_failing_scanner()

        assert ScannerFaultOutage.objects.filter(scanner=_FailingScanner.name).exists()

    def test_without_the_hook_core_records_the_failure_and_keeps_no_verdict(self) -> None:
        with self.without_hook():
            self._run_the_failing_scanner()

        assert ScannerFault.objects.get().error_class == "network"
        assert not ScannerFaultOutage.objects.exists()

    def test_an_unreadable_overlay_registry_leaves_the_recording_to_core(self) -> None:
        with patch("teatree.core.overlay_loader.get_all_overlays", side_effect=ImproperlyConfigured("broken")):
            _record_scanner_fault(_FailingScanner.name, "network", _CONNECT_FAULT)

        assert ScannerFault.objects.get().error_class == "network"
        assert not ScannerFaultOutage.objects.exists()


class TestAFailingScannerWhenTheRegistryCannotBeRead(_ConfirmedOutage):
    def test_core_sends_its_message_and_the_run_returns_its_result(self) -> None:
        with (
            patch("teatree.loop.scanner_error_notice.notify_with_fallback") as notify,
            patch("teatree.core.overlay_loader.get_all_overlays", side_effect=ImproperlyConfigured("broken")),
        ):
            label, _, message = _run_job(_ScannerJob(scanner=_FailingScanner(), overlay=""))

        assert label == _FailingScanner.name
        assert message.startswith("ScannerError[network]")
        assert notify.call_count == 1


def _loop_health_keys() -> list[str]:
    return [
        report.dedup_key for report in LoopHealthDetector().detect() if report.payload.get("kind") == "scanner_fault"
    ]


def _cause_key(scanner: str) -> str:
    return LoopHealthDetector().cause_key(ScannerFault.objects.get(scanner=scanner))


class TestConfirmedOutagesOpenNoPerScannerIncident(_ConfirmedOutage):
    def setUp(self) -> None:
        super().setUp()
        ScannerFault.objects.record_failure(
            "gitlab_approvals[t3-teatree]", error_class="network", detail=_CONNECT_FAULT
        )
        ScannerFault.objects.record_failure("mr_triage[t3-teatree]", error_class="KeyError", detail="iid")

    def test_only_the_fault_the_outage_does_not_explain_is_reported(self) -> None:
        assert _loop_health_keys() == [_cause_key("mr_triage[t3-teatree]")]

    def test_without_the_hook_every_open_fault_is_reported(self) -> None:
        with self.without_hook():
            assert sorted(_loop_health_keys()) == sorted(
                [_cause_key("gitlab_approvals[t3-teatree]"), _cause_key("mr_triage[t3-teatree]")]
            )


def _cheap_detector_names(overlay_name: str | None) -> list[str]:
    return [detector.name for detector in detectors_for_tier(Tier.CHEAP, overlay_name=overlay_name)]


class TestTheCheapTierWatchesTheFactoryHealth(TestCase):
    def test_the_detector_is_armed_whichever_overlay_the_cycle_is_for(self) -> None:
        for overlay_name in (FACTORY_OVERLAY, None):
            with self.subTest(overlay_name=overlay_name):
                assert _cheap_detector_names(overlay_name).count("factory_health") == 1

    def test_without_the_hook_the_tier_is_core_only(self) -> None:
        with patch.object(get_overlay(FACTORY_OVERLAY), "self_improve_detectors", None):
            assert "factory_health" not in _cheap_detector_names(FACTORY_OVERLAY)
