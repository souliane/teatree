import datetime as dt
import os
import shutil
import tempfile
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpcore
import httpx
from django.db import OperationalError, connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from teatree.backends.gitlab.client import GitLabCodeHost
from teatree.box_probe.forge_reach_record import DIRECTORY_ENV, STALE_AFTER
from teatree.config import get_effective_settings
from teatree.core.models import BotPing, Loop, ScannerFault, SelfImproveFiring
from teatree.forge_client.pool.admission import MAX_CONNECTS_PER_MINUTE
from teatree.forge_client.pool.pool import ForgePool
from teatree.incidents.factory_health import FactoryHealthIncidentDetector
from teatree.incidents.scanner_faults import unexplained_scanner_faults
from teatree.loop.domain_jobs import _run_job
from teatree.loop.job_identity import _ScannerJob
from teatree.loop.scanners import ClaudeSelfPrReviewScanner
from teatree.loop.scanners.self_pr_gitlab import GitLabSelfPrApi
from teatree.loop.self_improve.dedup import canonical_key
from teatree.loop.self_improve.detectors.base import ActionRung, DetectorReport
from teatree.loop.self_improve.detectors.loop_health import LoopHealthDetector
from teatree.loop.self_improve.schedule import Tier, detectors_for_tier
from teatree.ops.models import ScannerFaultOutage
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.types import ScannerError, ScannerErrorClass
from tests._forge_pool_kit import IPV4, IPV6, FakeClock, StubBackend, resolve_both_families
from tests._forge_reach_kit import Reach, write_gitlab_outage, write_reach
from tests._incident_cycle_kit import HOUR, T0, IncidentEscalationCase

FAKE_TOKEN = "test-token"
_PRESENCE = "factory_presence[t3-teatree]"
_BARE_CONNECT_FAULT = "[Errno 101] Network is unreachable"
_GITLAB_READ = "GitLab read of 'https://gitlab.com/example-group/example-product/-/merge_requests/7' failed: "
_OUTAGE_KEY = canonical_key("factory_health", "network:gitlab.com:443")
_STALE_KEY = canonical_key("factory_health", "network:probe_stale")


def _minutes(count: int) -> dt.timedelta:
    return dt.timedelta(minutes=count)


def _savepoints(queries: CaptureQueriesContext) -> int:
    return sum(row["sql"].startswith("SAVEPOINT") for row in queries)


def _verdict_writes(queries: CaptureQueriesContext) -> int:
    table = ScannerFaultOutage._meta.db_table
    return sum(row["sql"].startswith(("INSERT", "UPDATE", "DELETE")) and table in row["sql"] for row in queries)


def _database_is_locked_for_verdict_inserts(execute: Callable[..., Any], sql: str, *args: Any) -> Any:
    if sql.startswith("INSERT") and ScannerFaultOutage._meta.db_table in sql:
        msg = "canceling statement due to lock timeout"
        raise OperationalError(msg)
    return execute(sql, *args)


def _three_connect_faults() -> None:
    ScannerFault.objects.record_failure(
        _PRESENCE, error_class="network", detail=f"example-group/billingapi: {_BARE_CONNECT_FAULT}"
    )
    ScannerFault.objects.record_failure(
        "gitlab_approvals[t3-teatree]", error_class="ConnectError", detail=_BARE_CONNECT_FAULT
    )
    ScannerFault.objects.record_failure(
        "slack_broadcasts[t3-teatree]", error_class="network", detail=_GITLAB_READ + _BARE_CONNECT_FAULT
    )


def _scanner_key(label: str) -> str:
    return LoopHealthDetector().cause_key(ScannerFault.objects.get(scanner=label))


def _point_the_detector_at_a_record(case: TestCase) -> Path:
    directory = tempfile.TemporaryDirectory()
    case.addCleanup(directory.cleanup)
    record = Path(directory.name) / "forge-reach"
    environment = patch.dict(os.environ, {DIRECTORY_ENV: str(record)})
    environment.start()
    case.addCleanup(environment.stop)
    Loop.objects.update(last_run_at=timezone.now())
    return record


def _a_stack_that_runs_no_probes(case: TestCase) -> None:
    """The image makes the default record directory empty; only the gcp compose points the worker at a volume."""
    directory = tempfile.TemporaryDirectory()
    case.addCleanup(directory.cleanup)
    made_long_ago = (timezone.now() - dt.timedelta(days=1)).timestamp()
    os.utime(directory.name, (made_long_ago, made_long_ago))
    case.enterContext(patch("teatree.box_probe.forge_reach_record.DEFAULT_DIRECTORY", Path(directory.name)))
    Loop.objects.update(last_run_at=timezone.now())


class ForgeRecordCase(TestCase):
    def setUp(self) -> None:
        self.record = _point_the_detector_at_a_record(self)

    def reports(self) -> list[DetectorReport]:
        return FactoryHealthIncidentDetector().detect() + LoopHealthDetector().detect()

    def keys(self) -> list[str]:
        return [report.dedup_key for report in self.reports()]

    def per_scanner_keys(self) -> list[str]:
        return sorted({_scanner_key(label) for label in ScannerFault.objects.values_list("scanner", flat=True)})

    def scanner_keys_at(self, at: dt.datetime) -> list[str]:
        with patch("django.utils.timezone.now", return_value=at):
            return [key for key in self.keys() if "::cause::" in key]


class TestAProbeConfirmedOutageIsOneIncident(ForgeRecordCase):
    def test_the_default_cheap_detector_registry_reports_the_forge_outage(self) -> None:
        write_gitlab_outage(self.record)

        reports = [
            report
            for detector in detectors_for_tier(Tier.CHEAP, overlay_name="t3-teatree")
            if detector.name == "factory_health"
            for report in detector.detect()
        ]

        assert [report.dedup_key for report in reports] == [_OUTAGE_KEY]

    def test_three_scanners_failing_to_connect_are_one_report_naming_the_destination_family_and_outcome(self) -> None:
        _three_connect_faults()
        write_gitlab_outage(self.record)

        (report,) = self.reports()

        assert report.dedup_key == _OUTAGE_KEY
        assert report.requested_rung == ActionRung.SLACK
        assert "gitlab.com:443" in report.summary
        assert "IPv4" in report.summary
        assert "timeout" in report.summary

    def test_the_suggested_action_asks_for_the_flow_check_and_does_not_state_the_cause_as_fact(self) -> None:
        write_gitlab_outage(self.record)

        (report,) = self.reports()
        action = report.payload["suggested_action"]

        assert "flow counts at the failing minutes" in action
        assert "t3 teatree box forge-reach" in action
        assert "the gateway is out of source ports" not in action

    def test_two_detections_over_the_same_outage_carry_the_same_key_and_state(self) -> None:
        _three_connect_faults()
        write_gitlab_outage(self.record)
        (first,) = self.reports()

        write_reach(self.record, Reach(outcome="timeout", ago=dt.timedelta(seconds=10)))
        (second,) = self.reports()

        assert (first.dedup_key, first.state_hash) == (second.dedup_key, second.state_hash)

    def test_a_fault_that_is_not_a_connect_fault_is_still_reported_during_the_outage(self) -> None:
        _three_connect_faults()
        ScannerFault.objects.record_failure("mr_triage[t3-teatree]", error_class="KeyError", detail="iid")
        write_gitlab_outage(self.record)

        assert self.keys() == [_OUTAGE_KEY, _scanner_key("mr_triage[t3-teatree]")]

    def test_a_connect_fault_naming_a_host_the_probe_does_not_cover_is_still_reported(self) -> None:
        ScannerFault.objects.record_failure(
            "notion_sync[t3-teatree]", error_class="network", detail="Notion read of 'https://api.notion.com/v1' failed"
        )
        write_gitlab_outage(self.record)

        assert self.keys() == [_OUTAGE_KEY, _scanner_key("notion_sync[t3-teatree]")]

    def test_the_port_80_control_failing_alone_explains_no_scanner_fault(self) -> None:
        _three_connect_faults()
        for minute in range(1, 5):
            write_reach(self.record, Reach(port=80, outcome="timeout", ago=_minutes(minute)))

        assert sorted(self.keys()) == sorted(
            [canonical_key("factory_health", "network:gitlab.com:80"), *self.per_scanner_keys()]
        )

    def test_a_connect_fault_naming_slack_is_explained_by_slack_failing(self) -> None:
        ScannerFault.objects.record_failure(
            "slack_broadcasts[t3-teatree]",
            error_class="network",
            detail="Slack read of 'https://slack.com/api/auth.test' failed",
        )
        for minute in range(1, 5):
            write_reach(self.record, Reach(host="slack.com", outcome="timeout", ago=_minutes(minute)))

        assert self.keys() == [canonical_key("factory_health", "network:slack.com:443")]

    def test_a_connect_fault_of_the_forge_is_still_reported_while_only_slack_fails(self) -> None:
        ScannerFault.objects.record_failure(
            "gitlab_approvals[t3-teatree]", error_class="network", detail=_BARE_CONNECT_FAULT
        )
        ScannerFault.objects.record_failure(
            "slack_broadcasts[t3-teatree]", error_class="network", detail=_GITLAB_READ + _BARE_CONNECT_FAULT
        )
        for minute in range(1, 5):
            write_reach(self.record, Reach(host="slack.com", outcome="timeout", ago=_minutes(minute)))

        assert self.keys() == [
            canonical_key("factory_health", "network:slack.com:443"),
            _scanner_key("gitlab_approvals[t3-teatree]"),
            _scanner_key("slack_broadcasts[t3-teatree]"),
        ]

    def test_a_connect_fault_naming_two_hosts_is_still_reported_while_only_one_of_them_fails(self) -> None:
        ScannerFault.objects.record_failure(
            "slack_broadcasts[t3-teatree]",
            error_class="network",
            detail=f"{_GITLAB_READ}posting to 'https://slack.com/api/chat.postMessage' failed",
        )
        write_gitlab_outage(self.record)

        assert self.keys() == [_OUTAGE_KEY, _scanner_key("slack_broadcasts[t3-teatree]")]

    def test_a_connect_fault_of_the_forge_is_explained_while_slack_fails_beside_it(self) -> None:
        ScannerFault.objects.record_failure(
            "gitlab_approvals[t3-teatree]", error_class="network", detail=_BARE_CONNECT_FAULT
        )
        write_gitlab_outage(self.record)
        for minute in range(1, 5):
            write_reach(self.record, Reach(host="slack.com", outcome="timeout", ago=_minutes(minute)))

        assert self.keys() == [_OUTAGE_KEY, canonical_key("factory_health", "network:slack.com:443")]

    def test_ipv6_attempts_that_have_no_route_are_not_an_outage(self) -> None:
        for minute in range(1, 6):
            write_reach(self.record, Reach(family="ipv6", outcome="unrouted", errno=101, ago=_minutes(minute)))
            write_reach(self.record, Reach(ago=_minutes(minute)))

        assert self.reports() == []

    def test_one_failed_probe_among_good_ones_is_a_blip_not_an_outage(self) -> None:
        for minute in range(1, 6):
            write_reach(self.record, Reach(outcome="timeout" if minute == 3 else "ok", ago=_minutes(minute)))

        assert self.reports() == []

    def test_a_destination_that_stopped_failing_twelve_minutes_ago_is_no_longer_reported(self) -> None:
        for minute in range(12, 15):
            write_reach(self.record, Reach(outcome="timeout", ago=_minutes(minute)))
        for minute in (0, 5):
            write_reach(self.record, Reach(ago=_minutes(minute)))

        assert self.reports() == []

    def test_a_destination_whose_last_failure_is_ten_minutes_old_is_still_reported_between_two_probes(self) -> None:
        for minute in (10, 11, 12):
            write_reach(self.record, Reach(outcome="timeout", ago=_minutes(minute)))

        (report,) = self.reports()

        assert report.dedup_key == _OUTAGE_KEY


class TestWithoutAFreshProbeRecordEveryScannerIsReported(ForgeRecordCase):
    def test_with_no_record_at_all_each_scanner_is_reported_as_before(self) -> None:
        _three_connect_faults()

        assert sorted(self.keys()) == self.per_scanner_keys()

    def test_with_a_green_record_each_scanner_is_reported_as_before(self) -> None:
        _three_connect_faults()
        for minute in range(1, 5):
            write_reach(self.record, Reach(ago=_minutes(minute)))

        assert sorted(self.keys()) == self.per_scanner_keys()

    def test_the_stale_record_report_names_the_record_and_its_age(self) -> None:
        write_reach(self.record, Reach(ago=_minutes(42)))

        (report,) = self.reports()

        assert report.dedup_key == _STALE_KEY
        assert str(self.record) in report.summary
        assert "42 minutes" in report.summary

    def test_with_one_probe_dead_the_other_cannot_confirm_an_outage_and_the_stale_report_names_the_dead_one(
        self,
    ) -> None:
        _three_connect_faults()
        write_gitlab_outage(self.record)
        write_reach(self.record, Reach(vantage="agents-bridge", ago=_minutes(30)))

        reports = self.reports()

        assert sorted(report.dedup_key for report in reports) == sorted([*self.per_scanner_keys(), _STALE_KEY])
        (stale,) = [report for report in reports if report.dedup_key == _STALE_KEY]
        assert "agents-bridge: newest sample is 30 minutes old" in stale.summary


class TestOnAStackThatRunsNoProbes(TestCase):
    def test_the_empty_image_directory_is_not_a_stale_record_and_each_scanner_is_reported_as_before(self) -> None:
        _a_stack_that_runs_no_probes(self)
        _three_connect_faults()

        keys = [report.dedup_key for report in FactoryHealthIncidentDetector().detect() + LoopHealthDetector().detect()]

        assert sorted(keys) == sorted(
            {_scanner_key(label) for label in ScannerFault.objects.values_list("scanner", flat=True)}
        )


class TestTheOutageOpensOneRepairAndOnePulledNotice(IncidentEscalationCase):
    def setUp(self) -> None:
        super().setUp()
        self.record = _point_the_detector_at_a_record(self)

    def test_three_failing_scanners_open_one_repair_and_one_pulled_notice_naming_the_destination(self) -> None:
        _three_connect_faults()
        detector = FactoryHealthIncidentDetector()
        for minute in range(1, 5):
            write_reach(self.record, Reach(outcome="timeout", ago=_minutes(minute)), now=T0)
        self.cycle(detector, at=T0)
        for minute in range(1, 5):
            write_reach(self.record, Reach(outcome="timeout", ago=_minutes(minute)), now=T0 + HOUR)

        self.cycle(detector, at=T0 + HOUR)

        assert SelfImproveFiring.objects.filter(detector="factory_health").count() == 1
        assert self.slack.posts == []
        (notice,) = BotPing.objects.filter(
            status=BotPing.Status.PULLED, idempotency_key__startswith="self-improve:still-open:"
        )
        assert "gitlab.com:443" in notice.text


class _FailingScanner:
    name = "factory_presence"

    def __init__(self, error_class: ScannerErrorClass, detail: str) -> None:
        self.failure = ScannerError(scanner=self.name, error_class=error_class, detail=detail)

    def scan(self) -> list[object]:
        raise self.failure


class TestTheScannerMessageDuringAProbeConfirmedOutage(ForgeRecordCase):
    def messages_sent_for(self, scanner: _FailingScanner) -> int:
        with patch("teatree.loop.scanner_error_notice.notify_with_fallback") as notify:
            _run_job(_ScannerJob(scanner=scanner, overlay=""))
        return notify.call_count

    def connect_failure(self, detail: str = _BARE_CONNECT_FAULT) -> _FailingScanner:
        return _FailingScanner(ScannerErrorClass.NETWORK, detail)

    def test_a_connect_failure_sends_no_per_scanner_message_while_the_probe_confirms_the_outage(self) -> None:
        write_gitlab_outage(self.record)

        assert self.messages_sent_for(self.connect_failure()) == 0

    def test_the_failure_is_still_recorded_on_the_ledger(self) -> None:
        write_gitlab_outage(self.record)

        self.messages_sent_for(self.connect_failure())

        assert ScannerFault.objects.get().error_class == "network"

    def test_with_no_record_the_core_message_is_sent(self) -> None:
        assert self.messages_sent_for(self.connect_failure()) == 1

    def test_a_failure_that_is_not_a_connect_failure_is_sent_during_the_outage(self) -> None:
        write_gitlab_outage(self.record)

        assert self.messages_sent_for(_FailingScanner(ScannerErrorClass.AUTH, "token expired")) == 1

    def test_a_connect_failure_naming_a_host_the_probe_does_not_cover_is_sent_during_the_outage(self) -> None:
        write_gitlab_outage(self.record)

        assert self.messages_sent_for(self.connect_failure("Notion read of 'https://api.notion.com/v1' failed")) == 1


class TestTheFaultsAnOutageDoesNotExplain(ForgeRecordCase):
    def test_only_the_fault_that_is_not_a_connect_fault_remains_during_an_outage(self) -> None:
        _three_connect_faults()
        ScannerFault.objects.record_failure("mr_triage[t3-teatree]", error_class="KeyError", detail="iid")
        write_gitlab_outage(self.record)

        faults = unexplained_scanner_faults(timezone.now() - dt.timedelta(hours=1))

        assert [fault.scanner for fault in faults] == ["mr_triage[t3-teatree]"]


class TestScannerFaultsAreJudgedWhenTheyFailed(ForgeRecordCase):
    at = dt.datetime(2026, 10, 29, 16, 20, tzinfo=dt.UTC)
    label = "factory_own_mr_merge[t3-teatree][hook]"

    def record_fault(
        self, *, at: dt.datetime | None = None, error_class: str = "ConnectTimeout", label: str | None = None
    ) -> None:
        with patch("django.utils.timezone.now", return_value=at or self.at):
            ScannerFault.objects.record_failure(
                label or self.label,
                error_class=error_class,
                detail="gitlab.com:443: no connect slot free within 4.99777 s, the cap is 12 a minute",
            )

    def recovered_record(self) -> dt.datetime:
        write_gitlab_outage(self.record, now=self.at)
        detected = self.at + _minutes(36)
        for minute in range(36):
            write_reach(self.record, Reach(ago=_minutes(minute)), now=detected)
        return detected

    def test_an_outage_at_failure_stays_explained_after_recovery(self) -> None:
        self.record_fault()

        assert self.scanner_keys_at(self.recovered_record()) == []

    def test_a_fault_after_recovery_is_reported(self) -> None:
        detected = self.recovered_record()
        self.record_fault(at=self.at + _minutes(20))

        assert self.scanner_keys_at(detected) == [_scanner_key(self.label)]

    def test_a_later_outage_cannot_explain_an_earlier_fault(self) -> None:
        self.record_fault()
        write_reach(self.record, Reach(), now=self.at)
        detected = self.at + _minutes(15)
        write_gitlab_outage(self.record, now=detected)

        assert self.scanner_keys_at(detected) == [_scanner_key(self.label)]

    def test_a_non_connect_fault_during_the_outage_is_reported_after_recovery(self) -> None:
        self.record_fault(error_class="KeyError")

        assert self.scanner_keys_at(self.recovered_record()) == [_scanner_key(self.label)]

    def test_a_probe_silent_at_failure_cannot_be_made_fresh_by_later_samples(self) -> None:
        self.record_fault()
        write_gitlab_outage(self.record, now=self.at)
        write_reach(self.record, Reach(vantage="agents-bridge", ago=STALE_AFTER + _minutes(1)), now=self.at)
        detected = self.at + _minutes(2)
        write_reach(self.record, Reach(vantage="agents-bridge"), now=detected)

        assert self.scanner_keys_at(detected) == [_scanner_key(self.label)]

    def test_a_probe_started_after_failure_does_not_make_that_moment_stale(self) -> None:
        self.record_fault()
        detected = self.recovered_record()
        write_reach(self.record, Reach(vantage="agents-bridge"), now=detected)

        assert self.scanner_keys_at(detected) == []

    def test_the_read_reaches_the_oldest_open_fault_when_a_newer_one_is_open_beside_it(self) -> None:
        newer_label = "mr_triage[t3-teatree]"
        self.record_fault()
        write_gitlab_outage(self.record, now=self.at)
        newer = self.at + dt.timedelta(hours=20)
        self.record_fault(at=newer, label=newer_label)
        detected = newer + _minutes(5)
        write_reach(self.record, Reach(), now=detected)

        assert self.scanner_keys_at(detected) == [_scanner_key(newer_label)]

    def test_a_probe_stale_now_does_not_erase_the_outage_at_failure(self) -> None:
        self.record_fault()
        write_gitlab_outage(self.record, now=self.at)

        assert self.scanner_keys_at(self.at + _minutes(36)) == []


class _ScannerWithFailure:
    name = "factory_own_mr_merge"

    def __init__(self, failure: Exception) -> None:
        self.failure = failure

    def scan(self) -> list[object]:
        raise self.failure


class TestScannerFaultAttributionSurvivesProbeRecovery(ForgeRecordCase):
    label = "factory_own_mr_merge[t3-teatree][hook]"

    def run_scanner(self, failure: Exception, at: dt.datetime = T0) -> None:
        with (
            patch("django.utils.timezone.now", return_value=at),
            patch("teatree.loop.scanner_error_notice.notify_with_fallback"),
        ):
            _run_job(_ScannerJob(scanner=_ScannerWithFailure(failure), overlay="t3-teatree", overlay_hook=True))

    def recover_probe(self, at: dt.datetime) -> None:
        write_reach(self.record, Reach(), now=at)

    def test_raw_connect_failure_during_outage_stays_explained_after_recovery(self) -> None:
        write_gitlab_outage(self.record, now=T0)
        self.run_scanner(httpx.ConnectError(_BARE_CONNECT_FAULT))
        later = T0 + _minutes(30)
        self.recover_probe(later)

        assert self.scanner_keys_at(later) == []

    def test_a_fault_recorded_during_the_outage_stays_explained_when_the_record_is_gone(self) -> None:
        write_gitlab_outage(self.record, now=T0)
        self.run_scanner(httpx.ConnectError(_BARE_CONNECT_FAULT))
        shutil.rmtree(self.record)

        assert self.scanner_keys_at(T0 + _minutes(30)) == []

    def test_network_scanner_error_without_url_stays_explained_after_recovery(self) -> None:
        write_gitlab_outage(self.record, now=T0)
        failure = ScannerError(
            scanner="factory_own_mr_merge",
            error_class=ScannerErrorClass.NETWORK,
            detail=f"glab project lookup for example/project failed: ConnectError: {_BARE_CONNECT_FAULT}",
        )
        self.run_scanner(failure)
        later = T0 + _minutes(30)
        self.recover_probe(later)

        assert self.scanner_keys_at(later) == []

    def test_green_probe_failure_is_reported_now_and_one_hour_later(self) -> None:
        self.recover_probe(T0)
        self.run_scanner(httpx.ConnectError(_BARE_CONNECT_FAULT))

        assert self.scanner_keys_at(T0) == [_scanner_key(self.label)]
        self.recover_probe(T0 + HOUR)
        assert self.scanner_keys_at(T0 + HOUR) == [_scanner_key(self.label)]

    def test_new_failure_after_recovery_replaces_the_outage_verdict(self) -> None:
        write_gitlab_outage(self.record, now=T0)
        self.run_scanner(httpx.ConnectError(_BARE_CONNECT_FAULT))
        later = T0 + _minutes(30)
        self.recover_probe(later)

        self.run_scanner(httpx.ConnectError(_BARE_CONNECT_FAULT), at=later)

        assert self.scanner_keys_at(later) == [_scanner_key(self.label)]

    def test_non_connect_failure_during_outage_is_reported_after_recovery(self) -> None:
        write_gitlab_outage(self.record, now=T0)
        self.run_scanner(KeyError("iid"))
        later = T0 + _minutes(30)
        self.recover_probe(later)

        assert self.scanner_keys_at(later) == [_scanner_key(self.label)]

    def test_uncovered_host_is_reported_after_outage_recovery(self) -> None:
        write_gitlab_outage(self.record, now=T0)
        self.run_scanner(httpx.ConnectError("https://api.notion.com/v1 failed"))
        later = T0 + _minutes(30)
        self.recover_probe(later)

        assert self.scanner_keys_at(later) == [_scanner_key(self.label)]

    def test_a_repeat_failure_inside_cores_refresh_window_writes_nothing_and_opens_no_transaction(self) -> None:
        write_gitlab_outage(self.record, now=T0)
        self.run_scanner(httpx.ConnectError(_BARE_CONNECT_FAULT))
        with CaptureQueriesContext(connection) as queries:
            self.run_scanner(httpx.ConnectError(_BARE_CONNECT_FAULT))
        assert (_verdict_writes(queries), _savepoints(queries)) == (0, 0)
        later = T0 + _minutes(30)
        self.recover_probe(later)
        self.run_scanner(httpx.ConnectError(_BARE_CONNECT_FAULT), at=later)
        with CaptureQueriesContext(connection) as queries:
            self.run_scanner(httpx.ConnectError(_BARE_CONNECT_FAULT), at=later)
        assert (_verdict_writes(queries), _savepoints(queries)) == (0, 0)

    def test_a_repeat_failure_after_cores_refresh_window_writes_no_verdict_but_refreshes_the_fault(self) -> None:
        write_gitlab_outage(self.record, now=T0)
        self.run_scanner(httpx.ConnectError(_BARE_CONNECT_FAULT))
        later = T0 + _minutes(6)
        write_gitlab_outage(self.record, now=later)
        with CaptureQueriesContext(connection) as queries:
            self.run_scanner(httpx.ConnectError(_BARE_CONNECT_FAULT), at=later)
        assert _verdict_writes(queries) == 0
        assert ScannerFaultOutage.objects.filter(scanner=self.label).exists()
        assert ScannerFault.objects.get(scanner=self.label).last_failed_at == later

    def make_record_unreadable(self, at: dt.datetime) -> None:
        self.record.mkdir(parents=True, exist_ok=True)
        (self.record / f"unreadable-{at:%Y-%m-%d}.jsonl").mkdir()

    def test_a_failure_while_the_record_is_unreadable_gets_no_verdict_and_is_reported(self) -> None:
        write_gitlab_outage(self.record, now=T0)
        self.make_record_unreadable(T0)
        self.run_scanner(httpx.ConnectError(_BARE_CONNECT_FAULT))

        assert not ScannerFaultOutage.objects.filter(scanner=self.label).exists()
        assert ScannerFault.objects.filter(scanner=self.label).exists()
        assert self.scanner_keys_at(T0) == [_scanner_key(self.label)]

    def test_a_failure_while_the_record_is_unreadable_replaces_an_outage_verdict(self) -> None:
        write_gitlab_outage(self.record, now=T0)
        self.run_scanner(httpx.ConnectError(_BARE_CONNECT_FAULT))
        assert ScannerFaultOutage.objects.filter(scanner=self.label).exists()
        later = T0 + _minutes(30)
        write_gitlab_outage(self.record, now=later)
        self.make_record_unreadable(later)

        self.run_scanner(httpx.ConnectError(_BARE_CONNECT_FAULT), at=later)

        assert not ScannerFaultOutage.objects.filter(scanner=self.label).exists()
        assert self.scanner_keys_at(later) == [_scanner_key(self.label)]

    def test_a_failure_core_skips_as_unchanged_is_still_judged(self) -> None:
        self.recover_probe(T0)
        self.run_scanner(httpx.ConnectError(_BARE_CONNECT_FAULT))
        soon = T0 + _minutes(2)
        write_gitlab_outage(self.record, now=soon)
        self.run_scanner(httpx.ConnectError(_BARE_CONNECT_FAULT), at=soon)
        later = T0 + _minutes(30)
        self.recover_probe(later)

        assert self.scanner_keys_at(later) == []

    def test_a_verdict_that_cannot_be_written_records_no_fault(self) -> None:
        write_gitlab_outage(self.record, now=T0)
        with connection.execute_wrapper(_database_is_locked_for_verdict_inserts):
            self.run_scanner(httpx.ConnectError(_BARE_CONNECT_FAULT))

        assert not ScannerFault.objects.filter(scanner=self.label).exists()


class TestTheSelfPrReviewReadOfAGitLabProjectThroughThePool(ForgeRecordCase):
    label = "self_pr_review[t3-teatree]"
    slug = "example-group/example-product"
    read_url = "https://forge.test/api/v4/user"

    def pool_over(self, backend: StubBackend) -> ForgePool:
        self.enterContext(patch.dict(os.environ, {"NO_PROXY": "*", "no_proxy": "*"}))
        clock = FakeClock()
        pool = ForgePool(inner=backend, resolve=resolve_both_families, clock=clock, sleep=clock.sleep)
        host = GitLabCodeHost(token=FAKE_TOKEN, base_url="https://forge.test/api/v4")
        self.enterContext(patch.object(ForgePool, "_shared", pool))
        self.enterContext(patch.object(GitLabSelfPrApi, "_backend", return_value=host))
        return pool

    def scan_once(self) -> None:
        scanner = ClaudeSelfPrReviewScanner(
            repos=(self.slug,), api=GitLabSelfPrApi(token=FAKE_TOKEN), overlay="t3-teatree"
        )
        with patch("teatree.loop.scanner_error_notice.notify_with_fallback"):
            _run_job(_ScannerJob(scanner=scanner, overlay="t3-teatree"))

    def test_a_refused_connect_slot_during_the_outage_is_a_network_fault_and_opens_no_per_scanner_incident(
        self,
    ) -> None:
        timed_out = httpcore.ConnectTimeout("timed out")
        backend = StubBackend(failures=dict.fromkeys((IPV4, IPV6), timed_out))
        pool = self.pool_over(backend)
        for _ in range(MAX_CONNECTS_PER_MINUTE):
            if len(backend.connects) == MAX_CONNECTS_PER_MINUTE:
                break
            with suppress(httpx.ConnectTimeout):
                pool.client.get(self.read_url)
        assert len(backend.connects) == MAX_CONNECTS_PER_MINUTE
        write_gitlab_outage(self.record)

        self.scan_once()

        assert ScannerFault.objects.get(scanner=self.label).error_class == "network"
        assert ScannerFaultOutage.objects.filter(scanner=self.label).exists()
        assert self.keys() == [_OUTAGE_KEY]

    def scan_during_the_outage(self, backend: StubBackend) -> None:
        self.pool_over(backend)
        write_gitlab_outage(self.record)
        self.scan_once()

    def test_a_read_that_fails_without_a_transport_error_stays_unknown_and_is_reported_during_the_outage(self) -> None:
        project = b'{"id": 7, "path_with_namespace": "example-group/example-product", "path": "example-product"}'
        aliases = get_effective_settings(FACTORY_OVERLAY).user_identity_aliases
        author = (aliases[0].strip() if aliases else "bot").encode()
        backend = StubBackend(
            responses={
                b"/projects/example-group%2Fexample-product ": project,
                b"/user ": b'{"username": "bot"}',
                b"/merge_requests": b'[{"iid": 1, "labels": [], "author": {"username": "' + author + b'"}}]',
            }
        )

        self.scan_during_the_outage(backend)

        fault = ScannerFault.objects.get(scanner=self.label)
        assert (fault.error_class, "returned an incomplete entry" in fault.detail) == ("unknown", True)
        assert sorted(self.keys()) == sorted([_OUTAGE_KEY, _scanner_key(self.label)])

    def test_a_refused_credential_is_an_auth_fault_and_is_reported_during_the_outage(self) -> None:
        self.scan_during_the_outage(StubBackend(status=b"401 Unauthorized"))

        assert ScannerFault.objects.get(scanner=self.label).error_class == "auth"
        assert sorted(self.keys()) == sorted([_OUTAGE_KEY, _scanner_key(self.label)])

    def test_a_rate_limited_read_is_a_rate_limit_fault_and_is_reported_during_the_outage(self) -> None:
        self.scan_during_the_outage(StubBackend(status=b"429 Too Many Requests"))

        assert ScannerFault.objects.get(scanner=self.label).error_class == "rate_limit"
        assert sorted(self.keys()) == sorted([_OUTAGE_KEY, _scanner_key(self.label)])
