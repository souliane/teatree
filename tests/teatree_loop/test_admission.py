"""Loop-side assembly of the admission governor.

The two properties that matter here are operational, not arithmetic: a refusal is
LOUD, and every degraded path yields "no opinion" rather than a denial — a governor
that wedges the factory when it cannot read its own signals is worse than none.
"""

import datetime as dt
import logging
from unittest import mock

import pytest
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from teatree.config import get_effective_settings
from teatree.core.admission_governor import (
    AdmissionDecision,
    MachineSignal,
    YieldSignal,
    read_machine_signal,
    read_quota_signal,
)
from teatree.core.admission_pressure import UNREAD_QUOTA
from teatree.core.modelkit.task_failure_taxonomy import FailureKind
from teatree.core.models import ConfigSetting, Task, TaskAttempt
from teatree.core.models.anthropic_token_usage import AnthropicTokenUsage, TokenHealthReading
from teatree.credential_config import LIST_SETTING, TokenKind
from teatree.loop import admission
from teatree.utils import ram_scope
from teatree.utils.ram_scope import RamHeadroom
from tests.factories import TaskFactory

_IMPORT_ERROR = "Traceback (most recent call last):\nModuleNotFoundError: No module named 'defusedxml'"


class TestGovernorVerdictDegradesToNoOpinion:
    def test_a_raising_probe_yields_no_opinion_never_a_denial(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setattr(admission, "read_quota_signal", _boom)
        with caplog.at_level(logging.ERROR):
            assert admission.governor_verdict() is None
        assert "probe failed" in caplog.text


def _boom() -> None:
    message = "probe exploded"
    raise RuntimeError(message)


class TestRefusalIsVisible:
    def test_a_denial_is_logged_at_warning_with_its_reason(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        denied = AdmissionDecision(admit=False, reason="weekly window spent", ceiling=1, braked=True)
        monkeypatch.setattr(admission, "read_quota_signal", lambda: None)
        monkeypatch.setattr(admission, "read_machine_signal", lambda: None)
        monkeypatch.setattr(admission, "read_yield_signal", lambda: None)
        monkeypatch.setattr(admission, "decide_admission", lambda **_: denied)
        with caplog.at_level(logging.WARNING):
            verdict = admission.governor_verdict()
        assert verdict is denied
        assert "weekly window spent" in caplog.text


class TestTheVerdictReadsNoSetting(TestCase):
    """The worker supervisor polls this every 5 s, so a settings read would be paid every poll."""

    def test_the_ceiling_and_the_pressure_are_constants(self) -> None:
        table = ConfigSetting._meta.db_table
        with CaptureQueriesContext(connection) as resolution:
            get_effective_settings()
        admission.governor_verdict()  # the first poll fills the memoised account inventory
        with CaptureQueriesContext(connection) as verdict:
            admission.governor_verdict()
        assert any(table in query["sql"] for query in resolution.captured_queries)
        assert not any(table in query["sql"] for query in verdict.captured_queries)


class YieldSignalTestCase(TestCase):
    def test_counts_terminal_tasks_inside_the_window(self) -> None:
        for status in (Task.Status.COMPLETED, Task.Status.COMPLETED):
            TaskFactory(status=status)
        self._failed("result_error: the run ended without a clean result", tokens=900)
        signal = admission.read_yield_signal(timezone.now())
        assert (signal.completed, signal.failed) == (2, 1)

    def test_ignores_tasks_older_than_the_window(self) -> None:
        TaskFactory(status=Task.Status.COMPLETED)
        later = timezone.now() + admission.YIELD_WINDOW * 2
        assert admission.read_yield_signal(later).samples == 0

    @staticmethod
    def _failed(error: str, *, tokens: int | None = None) -> TaskAttempt:
        task = TaskFactory(status=Task.Status.FAILED)
        return TaskAttempt.objects.create(
            task=task, error=error, exit_code=1, input_tokens=tokens, output_tokens=tokens
        )

    def test_a_failure_before_any_model_call_is_not_zero_yield(self) -> None:
        for _ in range(2):
            TaskFactory(status=Task.Status.COMPLETED)
        for _ in range(21):
            attempt = self._failed(_IMPORT_ERROR)
        assert attempt.failure_kind == FailureKind.HARNESS_CRASH
        signal = admission.read_yield_signal(timezone.now())
        assert (signal.completed, signal.failed) == (2, 0)
        assert signal.collapsed is False

    def test_a_failure_that_made_no_model_call_is_never_zero_yield(self) -> None:
        for _ in range(2):
            TaskFactory(status=Task.Status.COMPLETED)
        TaskFactory(status=Task.Status.FAILED)
        for error in (
            "credential_missing: no Anthropic credential for this overlay",
            "config_invalid: the overlay settings did not validate",
            "unknown_overlay: no overlay named acme is registered",
            "spawn_failed: the agent process could not start",
        ):
            self._failed(error)
        self._failed("zero tokens reported", tokens=0)
        signal = admission.read_yield_signal(timezone.now())
        assert (signal.completed, signal.failed) == (2, 0)

    def test_a_failure_after_a_model_call_still_counts(self) -> None:
        self._failed(_IMPORT_ERROR, tokens=900)
        self._failed("result_error: the run ended without a clean result", tokens=900)
        assert admission.read_yield_signal(timezone.now()).failed == 2


class TestYieldCollapseDoesNotLatchTheMachineBrake(TestCase):
    def test_the_breaker_releases_once_the_yield_recovers_without_any_admission(self) -> None:
        between_the_brake_and_resume_floors = MachineSignal(cores=8, load1=1.0, ram_available_gb=5.0)
        with (
            mock.patch.object(admission, "read_quota_signal", return_value=UNREAD_QUOTA),
            mock.patch.object(admission, "read_machine_signal", return_value=between_the_brake_and_resume_floors),
            mock.patch.object(
                admission, "read_yield_signal", side_effect=[YieldSignal(completed=2, failed=21), YieldSignal(2, 0)]
            ),
        ):
            collapsed = admission.governor_verdict()
            recovered = admission.governor_verdict()
        assert collapsed is not None
        assert not collapsed.admit
        assert recovered is not None
        assert recovered.admit, recovered.reason


class QuotaSignalTestCase(TestCase):
    """The token signal reads the cache the routing selector already maintains."""

    def _record(self, *, u5h: float, u7d: float) -> None:
        now = timezone.now()
        account = f"acct/{u5h}-{u7d}"
        pool = ConfigSetting.objects.get_effective(LIST_SETTING[TokenKind.OAUTH]) or []
        ConfigSetting.objects.set_value(LIST_SETTING[TokenKind.OAUTH], [*pool, account])
        AnthropicTokenUsage.objects.record(
            account,
            TokenHealthReading(
                organization_id="org",
                utilization_5h=u5h,
                utilization_7d=u7d,
                status_5h="allowed",
                status_7d="allowed",
                reset_5h=now + dt.timedelta(hours=2),
                reset_7d=now + dt.timedelta(days=3),
            ),
            now=now,
        )

    def test_an_empty_cache_is_not_fresh(self) -> None:
        assert read_quota_signal(timezone.now()).fresh is False

    def test_reports_the_healthiest_account_and_its_weekly_runway(self) -> None:
        self._record(u5h=0.8, u7d=0.7)
        self._record(u5h=0.1, u7d=0.2)
        signal = read_quota_signal(timezone.now())
        assert signal.fresh
        assert signal.weekly_utilization == pytest.approx(0.2)
        assert signal.all_accounts_exhausted is False
        assert signal.seconds_to_weekly_reset == pytest.approx(3 * 24 * 3600, rel=1e-3)

    def test_every_account_over_the_limit_is_reported_exhausted(self) -> None:
        self._record(u5h=0.99, u7d=0.999)
        assert read_quota_signal(timezone.now()).all_accounts_exhausted is True


class TestMachineSignal:
    def test_reads_the_live_load_and_core_count(self) -> None:
        signal = read_machine_signal()
        assert signal.cores >= 1
        assert signal.load1 >= 0.0

    def test_populates_the_memory_reading_from_the_cgroup_aware_probe(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # The field was declared and populated by nothing, and every live caller
        # here passes no argument — so the default path is the only one that ever ran.
        monkeypatch.setattr(
            ram_scope,
            "read_ram_headroom",
            lambda: RamHeadroom(available_mib=9 * 1024, cgroup_limit_mib=None, host_available_mib=9 * 1024),
        )
        assert read_machine_signal().ram_available_gb == pytest.approx(9.0)

    def test_carries_an_injected_ram_reading(self) -> None:
        assert read_machine_signal(ram_available_gb=12.5).ram_available_gb == pytest.approx(12.5)

    def test_carries_the_cap_its_own_reading_is_bounded_by(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Without the cap the memory refusal is a bare number, and a cap that makes
        # the resume floor unreachable reads exactly like back-pressure that will pass.
        monkeypatch.setattr(
            ram_scope,
            "read_ram_headroom",
            lambda: RamHeadroom(available_mib=3584, cgroup_limit_mib=5 * 1024, host_available_mib=20 * 1024),
        )
        assert read_machine_signal().memory_cap_gb == pytest.approx(5.0)

    def test_an_injected_reading_carries_no_cap_because_its_scope_is_unknown(self) -> None:
        # Pairing a caller's figure with THIS cgroup's cap would diagnose the wrong container,
        # and re-probing would break the "never pay for a second probe" contract.
        assert read_machine_signal(ram_available_gb=12.5).memory_cap_gb is None
