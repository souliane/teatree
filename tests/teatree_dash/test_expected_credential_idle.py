"""Known quota/credit exhaustion is expected waiting; access and machine faults remain faults."""

import logging
import os
from datetime import timedelta
from functools import partial
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone

from teatree.agents.login_outage_alert import announce_every_login_out
from teatree.agents.usage_window import park_task_on_all_exhausted, pool_held_park, record_park
from teatree.core.admission_governor import MachineSignal
from teatree.core.factory.ai_credential_health import ai_credential_signals
from teatree.core.factory.health_signal import SignalCollection
from teatree.core.factory.operational_health import (
    HealthStatus,
    _admission_pressure_signals,
    read_health,
    reconcile_health,
)
from teatree.core.models import (
    AnthropicTokenUsage,
    BotPing,
    ConfigSetting,
    Mode,
    ModeOverride,
    OperatorIdentity,
    Session,
    Task,
    TaskAttempt,
    Ticket,
    UsageWindowState,
)
from teatree.core.models.anthropic_token_usage import TokenHealthReading
from teatree.core.models.known_issue import KnownIssue
from teatree.core.notify import notify_user
from teatree.core.send_proxy import SendVerdict
from teatree.credential_config import ENV_OAUTH_ACCOUNT, TokenKind
from teatree.credential_health import SourceHealth
from teatree.credential_inventory import CredentialIdle, reset_instance_credential_cache
from teatree.credential_recovery import record_funded, set_account_aside
from teatree.dash.health_bands import build_health_view
from teatree.loops.usage_window_recovery import recover_windows
from teatree.paid_gate import paid_verdict
from teatree.utils.secrets import SecretStoreError
from tests.teatree_dash.ac_markup import badges
from tests.teatree_dash.live_worker import a_worker_runs
from tests.teatree_dash.staff_testcase import StaffDashboardTestCase

LOGIN = "anthropic/test/oauth"
KEY = "anthropic/test/api-key"


def _verdict_is_danger(body: str) -> bool:
    verdict = body.split('id="verdict"', 1)[1].split("</p>", 1)[0]
    return badges(verdict)[0][2] == "danger"


class TestExpectedCredentialIdle(StaffDashboardTestCase):
    def setUp(self) -> None:
        self.now = timezone.now()
        self.reset = self.now + timedelta(hours=2)
        self.stored = {LOGIN: "invented-login", KEY: "invented-key"}
        self.enterContext(patch.dict(os.environ))
        for variable in ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY"):
            os.environ.pop(variable, None)
        for name in ("credential_inventory", "credential_config", "llm.credentials"):
            self.enterContext(patch(f"teatree.{name}.read_pass", side_effect=self._read))
        self.enterContext(patch("django.utils.timezone.now", return_value=self.now))
        self.enterContext(
            patch(
                "teatree.core.admission_governor.read_machine_signal",
                return_value=MachineSignal(cores=8, load1=0.1, ram_available_gb=20),
            )
        )
        reset_instance_credential_cache()
        self.addCleanup(reset_instance_credential_cache)
        ConfigSetting.objects.set_value("anthropic_oauth_pass_paths", [LOGIN])
        ConfigSetting.objects.set_value("anthropic_api_key_pass_paths", [KEY])

    def _read(self, entry: str) -> str:
        value = self.stored.get(entry, "")
        if value == "unreadable":
            message = "the invented test store cannot read it"
            raise SecretStoreError(message)
        return value

    def _spent(self, login: str = LOGIN, *, reset=None) -> None:
        AnthropicTokenUsage.objects.record(
            login,
            TokenHealthReading(
                organization_id=login,
                utilization_5h=0.1,
                utilization_7d=1.0,
                status_5h="allowed",
                status_7d="rejected",
                reset_5h=self.now + timedelta(minutes=5),
                reset_7d=reset or self.reset,
            ),
            now=self.now,
        )

    def _exhaust_everything(self) -> None:
        self._spent()
        set_account_aside(KEY, SourceHealth.CREDIT_EXHAUSTED, now=self.now)

    @staticmethod
    def _task(*, requester: str = "") -> Task:
        ticket = Ticket.objects.create(
            issue_url=f"https://example.test/issues/{Ticket.objects.count() + 1}", requested_by=requester
        )
        return Task.objects.create(
            ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding", status=Task.Status.CLAIMED
        )

    def _restore_login(self, at) -> None:
        AnthropicTokenUsage.objects.record(
            LOGIN,
            TokenHealthReading(
                organization_id=LOGIN,
                utilization_5h=0.1,
                utilization_7d=0.1,
                status_5h="allowed",
                status_7d="allowed",
                reset_5h=at + timedelta(hours=5),
                reset_7d=at + timedelta(days=5),
            ),
            now=at,
        )

    @staticmethod
    def _collect() -> SignalCollection:
        credentials, pressure = ai_credential_signals(), _admission_pressure_signals()
        return SignalCollection(credentials.signals + pressure.signals, credentials.unread + pressure.unread)

    def _reconcile(self) -> None:
        # Other factory collectors concern this private test venue; these two collectors are real.
        with patch("teatree.core.factory.operational_health.collect_signals", side_effect=self._collect):
            reconcile_health()

    def _page(self) -> str:
        response = self.client.get(reverse("dash:health_bands"))
        assert response.status_code == 200
        return response.content.decode()

    def test_known_spent_logins_and_credit_are_idle_in_the_control_plane_and_actual_dashboard(self) -> None:
        a_worker_runs()
        self._exhaust_everything()

        self._reconcile()

        assert read_health().status is HealthStatus.GREEN
        body = self._page()
        assert 'id="credential-idle"' in body
        assert "Idle" in body
        assert self.reset.strftime("%Y-%m-%d %H:%M") in body
        assert not _verdict_is_danger(body)

    def test_the_first_usable_reset_is_not_the_shorter_nonbinding_window(self) -> None:
        other = "anthropic/other/oauth"
        self.stored[other] = "invented-other-login"
        ConfigSetting.objects.set_value("anthropic_oauth_pass_paths", [LOGIN, other])
        self._exhaust_everything()
        sooner = self.now + timedelta(hours=1)
        self._spent(other, reset=sooner)

        body = self._page()

        assert sooner.strftime("%Y-%m-%d %H:%M") in body
        assert 'id="credential-idle"' in body

    def test_idle_without_a_known_reset_does_not_invent_a_recovery_time(self) -> None:
        ConfigSetting.objects.set_value("anthropic_oauth_pass_paths", [])
        set_account_aside(KEY, SourceHealth.CREDIT_EXHAUSTED, now=self.now)
        self._reconcile()

        assert read_health().status is HealthStatus.GREEN
        assert "No recovery time is known" in self._page()

    def test_a_usable_key_is_not_shown_as_idle(self) -> None:
        self._spent()
        self._reconcile()

        assert 'id="credential-idle"' not in self._page()

    def test_missing_unreadable_and_invalid_credentials_remain_faults_instead_of_idle(self) -> None:
        for reason in ("missing", "unreadable", "invalid"):
            with self.subTest(reason=reason):
                AnthropicTokenUsage.objects.all().delete()
                self.stored = {LOGIN: "invented-login", KEY: "invented-key"}
                if reason == "invalid":
                    for account in (LOGIN, KEY):
                        set_account_aside(account, SourceHealth.INVALID, now=self.now)
                else:
                    self.stored = {LOGIN: "" if reason == "missing" else "unreadable", KEY: ""}
                reset_instance_credential_cache()

                self._reconcile()

                assert read_health().status is HealthStatus.RED
                assert 'id="credential-idle"' not in self._page()

    def test_a_spent_login_beside_an_unreadable_key_is_not_explained_idle(self) -> None:
        self._spent()
        self.stored[KEY] = "unreadable"
        set_account_aside(KEY, SourceHealth.STORE_UNREADABLE, now=self.now)

        self._reconcile()

        assert read_health().status is HealthStatus.RED
        assert 'id="credential-idle"' not in self._page()

    def test_idle_preserves_a_manual_hold_and_an_unrelated_manual_fault(self) -> None:
        self._exhaust_everything()
        Mode.objects.update_or_create(name="off", defaults={"entries": {}, "allowed_actions": []})
        ModeOverride.objects.set_override("off", reason="The owner stopped work.")
        held = ModeOverride.objects.current()
        KnownIssue.objects.create(
            fingerprint="manual-disk-investigation",
            severity=KnownIssue.Severity.CRITICAL,
            summary="The disk needs investigation.",
            source=KnownIssue.Source.MANUAL,
        )

        self._reconcile()

        assert read_health().status is HealthStatus.RED
        assert ModeOverride.objects.current().pk == held.pk
        assert build_health_view().mode.mode == "off"
        body = self._page()
        assert "The disk needs investigation." in body
        assert _verdict_is_danger(body)

    def test_an_ambient_credit_window_is_expected_idle_without_exposing_the_key(self) -> None:
        ConfigSetting.objects.set_value("anthropic_api_key_pass_paths", [])
        os.environ["ANTHROPIC_API_KEY"] = "invented-ambient-key"
        self._spent()
        UsageWindowState.record_limit(lane=TaskAttempt.Lane.METERED, cause="api_credit", resets_at=None, now=self.now)

        self._reconcile()

        body = self._page()
        assert 'id="credential-idle"' in body
        assert "invented-ambient-key" not in body

    def test_a_healthy_ambient_key_does_not_borrow_the_environment_logins_exhaustion(self) -> None:
        ConfigSetting.objects.set_value("anthropic_oauth_pass_paths", [])
        ConfigSetting.objects.set_value("anthropic_api_key_pass_paths", [])
        os.environ["CLAUDE_CODE_OAUTH_TOKEN"] = "invented-ambient-login"
        os.environ["ANTHROPIC_API_KEY"] = "invented-ambient-key"
        self._spent(ENV_OAUTH_ACCOUNT)

        assert 'id="credential-idle"' not in self._page()

    def test_the_real_notification_ledger_posts_one_idle_notice_to_admins_and_allows_a_later_episode(self) -> None:
        self._exhaust_everything()
        backend = MagicMock()
        backend.post_message.return_value = {"ok": True, "ts": "123.001"}
        backend.get_permalink.return_value = "https://example.test/admin/123"
        notify = partial(notify_user, backend=backend, user_id="U-ADMIN")
        with (
            patch("teatree.core.notify_targets.admin_card_channel", return_value="C-ADMINS"),
            patch(
                "teatree.core.notify.route_send",
                side_effect=lambda asked: SendVerdict(allowed=True, payload=asked.payload, allowlist_ok=True),
            ),
        ):
            for _ in range(2):
                announce_every_login_out(paid_verdict(self.now), notify, logging.getLogger(__name__))

            assert backend.post_message.call_count == 1
            call = backend.post_message.call_args.kwargs
            assert call["channel"] == "C-ADMINS"
            assert "idle" in call["text"].lower()
            assert self.reset.strftime("%Y-%m-%d %H:%M") in call["text"]
            assert BotPing.objects.filter(status=BotPing.Status.SENT).count() == 1

            later = self.now + timedelta(minutes=20)
            record_funded(KEY, now=later)
            set_account_aside(KEY, SourceHealth.CREDIT_EXHAUSTED, now=later + timedelta(minutes=1))
            with patch("django.utils.timezone.now", return_value=later + timedelta(minutes=1)):
                announce_every_login_out(paid_verdict(later), notify, logging.getLogger(__name__))

            assert backend.post_message.call_count == 2
            assert BotPing.objects.filter(status=BotPing.Status.SENT).count() == 2

    def test_the_api_use_notice_does_not_silence_the_later_idle_transition(self) -> None:
        self._spent()
        backend = MagicMock()
        backend.post_message.return_value = {"ok": True, "ts": "123.001"}
        backend.get_permalink.return_value = "https://example.test/admin/123"
        notify = partial(notify_user, backend=backend, user_id="U-ADMIN")
        with (
            patch("teatree.core.notify_targets.admin_card_channel", return_value="C-ADMINS"),
            patch(
                "teatree.core.notify.route_send",
                side_effect=lambda asked: SendVerdict(allowed=True, payload=asked.payload, allowlist_ok=True),
            ),
        ):
            announce_every_login_out(paid_verdict(self.now), notify, logging.getLogger(__name__))
            set_account_aside(KEY, SourceHealth.CREDIT_EXHAUSTED, now=self.now)
            for _ in range(2):
                announce_every_login_out(paid_verdict(self.now), notify, logging.getLogger(__name__))

        assert backend.post_message.call_count == 2
        first, second = [call.kwargs for call in backend.post_message.call_args_list]
        assert first["channel"] == second["channel"] == "C-ADMINS"
        assert "Runs go to the API key" in first["text"]
        assert "The factory is idle" in second["text"]
        assert (
            BotPing.objects.filter(status=BotPing.Status.SENT, idempotency_key__startswith="all-logins-out:").count()
            == 1
        )
        assert (
            BotPing.objects.filter(status=BotPing.Status.SENT, idempotency_key__startswith="credential-idle:").count()
            == 1
        )

    def test_an_api_only_exhausted_pool_posts_one_notice_without_inventing_a_reset(self) -> None:
        ConfigSetting.objects.set_value("anthropic_oauth_pass_paths", [])
        set_account_aside(KEY, SourceHealth.CREDIT_EXHAUSTED, now=self.now)
        backend = MagicMock()
        backend.post_message.return_value = {"ok": True, "ts": "123.001"}
        backend.get_permalink.return_value = "https://example.test/admin/123"
        notify = partial(notify_user, backend=backend, user_id="U-ADMIN")
        with (
            patch("teatree.core.notify_targets.admin_card_channel", return_value="C-ADMINS"),
            patch(
                "teatree.core.notify.route_send",
                side_effect=lambda asked: SendVerdict(allowed=True, payload=asked.payload, allowlist_ok=True),
            ),
        ):
            for _ in range(2):
                announce_every_login_out(paid_verdict(self.now), notify, logging.getLogger(__name__))

        backend.post_message.assert_called_once()
        assert "No recovery time is known" in backend.post_message.call_args.kwargs["text"]
        assert backend.post_message.call_args.kwargs["channel"] == "C-ADMINS"

    def test_an_actual_credit_park_has_one_idle_notice_and_no_access_failure_or_reminder(self) -> None:
        self._exhaust_everything()
        task = self._task()
        backend = MagicMock()
        backend.post_message.return_value = {"ok": True, "ts": "123.001"}
        backend.get_permalink.return_value = "https://example.test/admin/123"
        notify = partial(notify_user, backend=backend, user_id="U-ADMIN")
        with (
            patch("teatree.core.notify_targets.admin_card_channel", return_value="C-ADMINS"),
            patch("teatree.agents.usage_window.notify_user", notify),
            patch(
                "teatree.core.notify.route_send",
                side_effect=lambda asked: SendVerdict(allowed=True, payload=asked.payload, allowlist_ok=True),
            ),
        ):
            park_task_on_all_exhausted(task, resets_at=None, lane=TaskAttempt.Lane.METERED, now=self.now)

        task.refresh_from_db()
        assert task.status == Task.Status.PENDING
        assert task.not_before > self.reset
        backend.post_message.assert_called_once()
        assert "The factory is idle" in backend.post_message.call_args.kwargs["text"]
        assert not KnownIssue.objects.open().filter(kind="access_refused").exists()
        assert read_health().status is HealthStatus.GREEN

    def test_a_subscription_reset_releases_the_real_api_pool_park_without_unspending_its_key(self) -> None:
        self._exhaust_everything()
        task = self._task()
        with patch("teatree.agents.usage_window.notify_user"):
            park_task_on_all_exhausted(task, resets_at=None, lane=TaskAttempt.Lane.METERED, now=self.now)
        self._restore_login(self.reset)

        with (
            patch("django.utils.timezone.now", return_value=self.reset),
            patch("teatree.credential_recovery.read_api_key_status") as paid_probe,
        ):
            recovered = recover_windows(self.reset)

        task.refresh_from_db()
        assert recovered.released == 1
        assert task.status == Task.Status.PENDING
        assert task.not_before is None
        assert AnthropicTokenUsage.objects.get(pass_path=KEY).is_ruled_out(self.reset)
        paid_probe.assert_not_called()

    def test_a_recovered_instance_login_does_not_release_a_persons_api_pin_or_a_manual_hold(self) -> None:
        self._exhaust_everything()
        ConfigSetting.objects.set_value("agent_harness_provider", "api_key")
        user = get_user_model().objects.create_user("api-owner")
        OperatorIdentity.objects.create(user=user, platform="gitlab", handle="api-owner")
        private = self._task(requester="gitlab:api-owner")
        manual = self._task()
        for task, reason in (
            (private, pool_held_park(TokenKind.API_KEY)),
            (manual, "operator_paused: keep this stopped"),
        ):
            TaskAttempt.objects.create(task=task, ended_at=self.now, error=reason)
            task.park(not_before=self.now + timedelta(days=1))
        self._restore_login(self.reset)

        with patch("django.utils.timezone.now", return_value=self.reset):
            recover_windows(self.reset)

        for task in (private, manual):
            task.refresh_from_db()
            assert task.not_before > self.reset

    def test_instance_credit_idle_does_not_hide_a_personal_tasks_actual_authentication_fault(self) -> None:
        self._exhaust_everything()
        user = get_user_model().objects.create_user("personal-auth-owner")
        OperatorIdentity.objects.create(user=user, platform="gitlab", handle="personal-auth-owner")
        private = self._task(requester="gitlab:personal-auth-owner")

        with patch("teatree.agents.usage_window.notify_user") as idle_notice:
            record_park(
                private,
                reason="limit_parked: provider_access_denied: the personal key was refused",
                not_before=self.reset,
            )

        idle_notice.assert_not_called()
        assert KnownIssue.objects.open().filter(kind="access_refused").exists()

    def test_an_api_only_window_without_usage_rows_drives_idle_the_dashboard_and_the_notice(self) -> None:
        ConfigSetting.objects.set_value("anthropic_oauth_pass_paths", [])
        ConfigSetting.objects.set_value("anthropic_api_key_pass_paths", [])
        os.environ["ANTHROPIC_API_KEY"] = "invented-api-only-key"
        assert not AnthropicTokenUsage.objects.exists()
        UsageWindowState.record_limit(lane=TaskAttempt.Lane.METERED, cause="api_credit", resets_at=None, now=self.now)
        notify = MagicMock()

        idle = CredentialIdle.read(self.now)
        page = self._page()
        announce_every_login_out(paid_verdict(self.now), notify, logging.getLogger(__name__))

        assert (idle is not None, 'id="credential-idle"' in page, notify.call_count) == (True, True, 1)
        assert "No recovery time is known" in page
        assert "invented-api-only-key" not in page
        assert not AnthropicTokenUsage.objects.exists()

    def test_a_credit_window_does_not_prove_other_configured_or_exported_sources_exhausted(self) -> None:
        other = "anthropic/other/api-key"
        self.stored[other] = "invented-other-key"
        for source in ("configured", "exported"):
            for healthy in (False, True):
                with self.subTest(source=source, healthy=healthy):
                    AnthropicTokenUsage.objects.filter(pass_path__in=[KEY, other, ENV_OAUTH_ACCOUNT]).delete()
                    ConfigSetting.objects.set_value("anthropic_oauth_pass_paths", [])
                    ConfigSetting.objects.set_value(
                        "anthropic_api_key_pass_paths", [KEY, other] if source == "configured" else []
                    )
                    os.environ["ANTHROPIC_API_KEY"] = "invented-ambient-key"
                    os.environ.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
                    if source == "exported":
                        os.environ["CLAUDE_CODE_OAUTH_TOKEN"] = "invented-ambient-login"
                    if healthy:
                        record_funded(other if source == "configured" else ENV_OAUTH_ACCOUNT, now=self.now)
                    reset_instance_credential_cache()
                    UsageWindowState.record_limit(
                        lane=TaskAttempt.Lane.METERED, cause="api_credit", resets_at=None, now=self.now
                    )
                    notify = MagicMock()

                    idle = CredentialIdle.read(self.now)
                    page = self._page()
                    announce_every_login_out(paid_verdict(self.now), notify, logging.getLogger(__name__))

                    assert idle is None
                    assert 'id="credential-idle"' not in page
                    notify.assert_not_called()
