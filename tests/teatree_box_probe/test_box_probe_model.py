"""The model row of `t3 teatree box probe`: whether the credential a t3-teatree dispatch would use is accepted."""

import datetime as dt
import os
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from teatree.box_probe import box_probe, box_probe_model
from teatree.box_probe.box_probe_rows import Row, State
from teatree.config import AgentHarness, AgentHarnessProvider
from teatree.core.models import AnthropicTokenUsage, ConfigSetting, TaskAttempt, UsageWindowState
from teatree.core.models.anthropic_token_usage import TokenHealthReading
from teatree.core.models.config_setting import GLOBAL_SCOPE
from teatree.credential_readings import reading_from
from teatree.deploy_roles import ROLE_SETTING, Role
from teatree.llm.anthropic_limits import LimitCause
from teatree.llm.credentials import Credential
from teatree.llm.rate_limits import MeteredKeySnapshot, RateLimitProbeError, RateLimitSnapshot
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.secret_store.secret_registry import INSTANCE_MODEL_ACCOUNTS
from teatree.utils.secrets import SecretStoreError
from tests._factory_store_fakes import CANARY, fake_venue
from tests._memory_secret_store import store_holding

_TOKEN = "not-a-real-token-0123456789"
_OTHER_CHECKS = (
    "gitlab_row",
    "followup_repos_row",
    "slack_row",
    "notion_row",
    "skills_row",
    "setup_row",
    "loops_row",
    "loop_presets_row",
    "self_improve_row",
    "deployment_mode_row",
)

_OAUTH_ROUTING = "anthropic_oauth_pass_paths"
_API_KEY_ROUTING = "anthropic_api_key_pass_paths"
_ACCOUNT = "anthropic/factory/oauth-token"
_SPARE_ACCOUNT = "anthropic/factory-spare/oauth-token"
_GLOBAL_ACCOUNT = "anthropic/other-scope/oauth-token"
_API_KEY_ACCOUNT = "anthropic/factory/api-key"
_AMBIENT_PINS = ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "T3_AGENT_HARNESS", "T3_AGENT_HARNESS_PROVIDER")


def _secret_of(account: str) -> str:
    return f"{_TOKEN}/{account}"


class TestModel(TestCase):
    """The model row resolves the credential the way a t3-teatree dispatch does: env token, then the routed account."""

    def setUp(self) -> None:
        self.enterContext(patch.dict(os.environ))
        for pin in _AMBIENT_PINS:
            os.environ.pop(pin, None)
        self.venue = self.enterContext(fake_venue(mounted=False))
        self.held = self.enterContext(store_holding({}))
        self.addCleanup(Credential.forget_resolved)

    @staticmethod
    def _pin(provider: AgentHarnessProvider) -> None:
        ConfigSetting.objects.set_value("agent_harness_provider", provider.value, FACTORY_OVERLAY)

    def _route(self, setting: str, *accounts: str, scope: str = FACTORY_OVERLAY, stored: bool = True) -> None:
        for account in accounts if stored else ():
            self.held.entries[account] = _secret_of(account)
        ConfigSetting.objects.set_value(setting, list(accounts), scope)

    @staticmethod
    def _exhaust(account: str) -> None:
        reset = timezone.now() + dt.timedelta(hours=4)
        spent = RateLimitSnapshot.from_headers(
            {
                "anthropic-ratelimit-unified-5h-status": "rejected",
                "anthropic-ratelimit-unified-5h-utilization": "1.0",
                "anthropic-ratelimit-unified-5h-reset": str(int(reset.timestamp())),
            }
        )
        AnthropicTokenUsage.objects.record(account, reading_from(spent), now=timezone.now())

    def test_route_rows_skips_a_lane_nobody_configured_and_names_each_row_by_its_provider(self) -> None:
        self._pin(AgentHarnessProvider.SUBSCRIPTION_OAUTH)
        self._route(_OAUTH_ROUTING, _ACCOUNT)
        probe = Mock(return_value=RateLimitSnapshot.from_headers({}))

        with patch.object(box_probe_model, "read_rate_limits", probe):
            rows = box_probe_model.route_rows()

        assert [(row.check, row.state) for row in rows] == [("model:subscription_oauth", State.OK)]

    def test_a_routed_subscription_account_signs_the_probe_when_the_env_holds_no_token(self) -> None:
        self._pin(AgentHarnessProvider.SUBSCRIPTION_OAUTH)
        self._route(_OAUTH_ROUTING, _ACCOUNT)
        probe = Mock(return_value=RateLimitSnapshot.from_headers({}))
        with patch.object(box_probe_model, "read_rate_limits", probe):
            row = box_probe_model.model_row()

        assert (row.check, row.state) == ("model", State.OK)
        probe.assert_called_once_with(_secret_of(_ACCOUNT), is_oauth=True)
        assert _TOKEN not in row.detail

    def test_the_env_token_wins_over_a_routed_account(self) -> None:
        self._pin(AgentHarnessProvider.SUBSCRIPTION_OAUTH)
        self._route(_OAUTH_ROUTING, _ACCOUNT)
        os.environ["CLAUDE_CODE_OAUTH_TOKEN"] = _TOKEN
        probe = Mock(return_value=RateLimitSnapshot.from_headers({}))
        with patch.object(box_probe_model, "read_rate_limits", probe):
            box_probe_model.model_row()

        probe.assert_called_once_with(_TOKEN, is_oauth=True)

    def test_the_probe_signs_with_the_account_routed_for_t3_teatree_not_the_global_one(self) -> None:
        self._pin(AgentHarnessProvider.SUBSCRIPTION_OAUTH)
        self._route(_OAUTH_ROUTING, _ACCOUNT)
        self._route(_OAUTH_ROUTING, _GLOBAL_ACCOUNT, scope=GLOBAL_SCOPE)
        probe = Mock(return_value=RateLimitSnapshot.from_headers({}))
        with patch.object(box_probe_model, "read_rate_limits", probe):
            box_probe_model.model_row()

        probe.assert_called_once_with(_secret_of(_ACCOUNT), is_oauth=True)

    def test_a_metered_key_row_signs_nothing_while_a_login_can_serve(self) -> None:
        self._route(_OAUTH_ROUTING, _ACCOUNT)
        self._route(_API_KEY_ROUTING, _API_KEY_ACCOUNT)
        key_probe = Mock(return_value=MeteredKeySnapshot.funded({}))
        with (
            patch.object(box_probe_model, "read_api_key_status", key_probe),
            patch.object(box_probe_model, "read_rate_limits", Mock(return_value=RateLimitSnapshot.from_headers({}))),
        ):
            rows = {row.check: row for row in box_probe_model.route_rows()}

        key_probe.assert_not_called()
        assert rows["model:anthropic_api"].state is State.OK
        assert "not probed" in rows["model:anthropic_api"].detail

    def test_a_metered_key_row_is_probed_once_every_login_is_out(self) -> None:
        self._route(_OAUTH_ROUTING, _ACCOUNT)
        self._route(_API_KEY_ROUTING, _API_KEY_ACCOUNT)
        now = timezone.now()
        spent = TokenHealthReading(
            organization_id="org-spent",
            utilization_5h=0.1,
            utilization_7d=1.0,
            status_5h="allowed",
            status_7d="rejected",
            reset_5h=None,
            reset_7d=now + dt.timedelta(days=2),
        )
        AnthropicTokenUsage.objects.record(_ACCOUNT, spent, now=now)
        key_probe = Mock(return_value=MeteredKeySnapshot.funded({}))
        with (
            patch.object(box_probe_model, "read_api_key_status", key_probe),
            patch.object(box_probe_model, "read_rate_limits", Mock(return_value=RateLimitSnapshot.from_headers({}))),
        ):
            box_probe_model.route_rows()

        key_probe.assert_called_once_with(_secret_of(_API_KEY_ACCOUNT))

    def test_a_funded_metered_key_the_api_accepts_is_ok(self) -> None:
        self._pin(AgentHarnessProvider.API_KEY)
        self._route(_API_KEY_ROUTING, _API_KEY_ACCOUNT)
        probe = Mock(return_value=MeteredKeySnapshot.funded({}))
        with patch.object(box_probe_model, "read_api_key_status", probe):
            row = box_probe_model.model_row()

        assert row.state is State.OK
        probe.assert_called_once_with(_secret_of(_API_KEY_ACCOUNT))
        assert _TOKEN not in row.detail

    def test_a_key_out_of_credits_is_red_though_it_authenticated(self) -> None:
        self._pin(AgentHarnessProvider.API_KEY)
        os.environ["ANTHROPIC_API_KEY"] = _TOKEN
        with patch.object(box_probe_model, "read_api_key_status", return_value=MeteredKeySnapshot.depleted({})):
            row = box_probe_model.model_row()

        assert row.state is State.RED
        assert "credit" in row.detail

    def test_a_subscription_whose_window_is_spent_is_red(self) -> None:
        self._pin(AgentHarnessProvider.SUBSCRIPTION_OAUTH)
        os.environ["CLAUDE_CODE_OAUTH_TOKEN"] = _TOKEN
        spent = RateLimitSnapshot.from_headers({"anthropic-ratelimit-unified-status": "rejected"})
        with patch.object(box_probe_model, "read_rate_limits", return_value=spent):
            row = box_probe_model.model_row()

        assert row.state is State.RED

    def test_a_rejected_credential_is_red_and_never_echoes_the_token(self) -> None:
        self._pin(AgentHarnessProvider.API_KEY)
        os.environ["ANTHROPIC_API_KEY"] = _TOKEN
        refusal = RateLimitProbeError("api-key probe returned status 401")
        with patch.object(box_probe_model, "read_api_key_status", side_effect=refusal):
            row = box_probe_model.model_row()

        assert row.state is State.RED
        assert "401" in row.detail
        assert _TOKEN not in row.detail

    def test_no_env_token_and_no_routed_account_is_the_ai_credential_row_not_a_model_row(self) -> None:
        self._pin(AgentHarnessProvider.SUBSCRIPTION_OAUTH)
        row = box_probe_model.model_row()

        assert (row.check, row.state) == ("ai-credential", State.RED)
        assert "no AI credential configured" in row.detail
        assert "CLAUDE_CODE_OAUTH_TOKEN" in row.detail
        assert _OAUTH_ROUTING in row.detail

    def test_a_role_that_mounts_no_model_login_warns_to_run_the_probe_in_the_worker(self) -> None:
        self._pin(AgentHarnessProvider.SUBSCRIPTION_OAUTH)
        os.environ[ROLE_SETTING] = Role.ADMIN
        for routed in ((), (_ACCOUNT,)):
            with self.subTest(routed=routed):
                self._route(_OAUTH_ROUTING, *routed, stored=False)

                row = box_probe_model.model_row()

                assert row == Row(
                    "ai-credential", State.WARN, "this role mounts no model login; run the probe in the worker"
                )

    def test_the_worker_holding_no_login_is_still_red(self) -> None:
        self._pin(AgentHarnessProvider.SUBSCRIPTION_OAUTH)
        os.environ[ROLE_SETTING] = Role.WORKER

        row = box_probe_model.model_row()

        assert (row.check, row.state) == ("ai-credential", State.RED)
        assert "no AI credential configured" in row.detail

    def test_an_unconfigured_metered_lane_names_the_metered_credential(self) -> None:
        self._pin(AgentHarnessProvider.API_KEY)
        row = box_probe_model.model_row()

        assert (row.check, row.state) == ("ai-credential", State.RED)
        assert "ANTHROPIC_API_KEY" in row.detail
        assert _API_KEY_ROUTING in row.detail

    def test_a_routed_account_with_no_stored_entry_is_a_model_row_not_an_ai_credential_row(self) -> None:
        self._pin(AgentHarnessProvider.SUBSCRIPTION_OAUTH)
        self._route(_OAUTH_ROUTING, _ACCOUNT, stored=False)
        row = box_probe_model.model_row()

        assert (row.check, row.state) == ("model", State.RED)
        assert _ACCOUNT in row.detail

    def test_an_unreadable_store_is_one_model_row_and_every_other_row_still_prints(self) -> None:
        self._pin(AgentHarnessProvider.SUBSCRIPTION_OAUTH)
        self._route(_OAUTH_ROUTING, _ACCOUNT)
        self.enterContext(patch.object(self.held, "read", side_effect=SecretStoreError("unreadable")))
        others = {name: Mock(return_value=Row(name, State.OK, "")) for name in _OTHER_CHECKS}
        others |= {
            "cli_rows": Mock(return_value=[]),
            "secrets_rows": Mock(return_value=[]),
            "work_rows": Mock(return_value=[Row("started-tickets", State.OK, "")]),
        }
        with patch.multiple(box_probe, **others):
            rows = box_probe.collect(home=Path())

        [model] = [row for row in rows if row.check == "model"]
        assert model.state is State.RED
        assert {*_OTHER_CHECKS, "started-tickets"} <= {row.check for row in rows}

    def test_a_store_that_fails_while_the_failover_provider_probes_the_metered_lane_is_a_model_row(self) -> None:
        self._pin(AgentHarnessProvider.SUBSCRIPTION_THEN_API_KEY)
        self._route(_API_KEY_ROUTING, _API_KEY_ACCOUNT)
        UsageWindowState.record_limit(
            lane=TaskAttempt.Lane.SUBSCRIPTION,
            cause=LimitCause.SUBSCRIPTION_WEEKLY.value,
            resets_at=timezone.now() + dt.timedelta(hours=4),
        )
        self.enterContext(patch.object(self.held, "read", side_effect=SecretStoreError("unreadable")))
        row = box_probe_model.model_row()

        assert (row.check, row.state) == ("model", State.RED)

    def test_every_routed_account_freshly_exhausted_is_a_model_row_naming_the_reset(self) -> None:
        self._pin(AgentHarnessProvider.SUBSCRIPTION_OAUTH)
        self._route(_OAUTH_ROUTING, _ACCOUNT, _SPARE_ACCOUNT)
        self._exhaust(_ACCOUNT)
        self._exhaust(_SPARE_ACCOUNT)
        row = box_probe_model.model_row()

        assert (row.check, row.state) == ("model", State.RED)
        assert "spent" in row.detail
        assert "earliest reset" in row.detail

    def test_the_failover_provider_resolves_to_the_subscription_while_the_plan_lane_is_not_exhausted(self) -> None:
        self._pin(AgentHarnessProvider.SUBSCRIPTION_THEN_API_KEY)
        self._route(_OAUTH_ROUTING, _ACCOUNT)
        probe = Mock(return_value=RateLimitSnapshot.from_headers({}))
        with patch.object(box_probe_model, "read_rate_limits", probe):
            row = box_probe_model.model_row()

        assert (row.check, row.state) == ("model", State.OK)
        probe.assert_called_once_with(_secret_of(_ACCOUNT), is_oauth=True)

    def test_an_unpinned_provider_is_red(self) -> None:
        row = box_probe_model.model_row()

        assert (row.check, row.state) == ("model", State.RED)

    def test_a_non_anthropic_provider_warns_rather_than_speaking_for_it(self) -> None:
        ConfigSetting.objects.set_value("agent_harness", AgentHarness.PYDANTIC_AI.value, FACTORY_OVERLAY)
        self._pin(AgentHarnessProvider.OPENAI_COMPATIBLE)
        row = box_probe_model.model_row()

        assert row.state is State.WARN


class TestModelRoutedByEnlistment(TestCase):
    @pytest.mark.real_secret_store
    def test_the_model_row_routes_to_a_mounted_subscription_login(self) -> None:
        probe = Mock(return_value=RateLimitSnapshot.from_headers({}))
        with (
            fake_venue() as venue,
            patch.object(
                box_probe_model,
                "get_effective_settings",
                return_value=SimpleNamespace(agent_harness_provider=AgentHarnessProvider.SUBSCRIPTION_OAUTH),
            ),
            patch.object(box_probe_model, "read_rate_limits", probe),
            patch.dict(os.environ, {"CLAUDE_CODE_OAUTH_TOKEN": ""}),
        ):
            venue.mount_file(INSTANCE_MODEL_ACCOUNTS["oauth"].ids.cluster, CANARY)

            row = box_probe_model.model_row()

        assert row.state is State.OK
        probe.assert_called_once_with(CANARY, is_oauth=True)


class TestProbeCommandWithoutAnAiCredential(TestCase):
    def test_prints_the_ai_credential_row_and_no_model_row_and_exits_non_zero(self) -> None:
        self.enterContext(patch.dict(os.environ))
        for pin in _AMBIENT_PINS:
            os.environ.pop(pin, None)
        self.enterContext(fake_venue())
        ConfigSetting.objects.set_value(
            "agent_harness_provider", AgentHarnessProvider.SUBSCRIPTION_OAUTH.value, FACTORY_OVERLAY
        )
        only_the_model_check = patch.object(
            box_probe, "collect", side_effect=lambda *, home: [box_probe_model.model_row()]
        )
        out = StringIO()
        with only_the_model_check, pytest.raises(SystemExit) as exited:
            call_command("box", "probe", stdout=out)

        [row] = out.getvalue().splitlines()
        assert row.startswith("ai-credential\tred\tno AI credential configured")
        assert exited.value.code == 1


class TestBoxProbeModel:
    @pytest.mark.django_db
    def test_failed_pass_read_keeps_a_personal_keyring_path_out_of_probe_output_and_logs(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        personal_path = "/Users/alice/private-keyring"
        out = StringIO()
        err = StringIO()
        Credential.forget_resolved()
        try:
            with fake_venue(mounted=False) as venue, patch.dict(os.environ, {"GNUPGHOME": personal_path}):
                for pin in _AMBIENT_PINS:
                    os.environ.pop(pin, None)
                ConfigSetting.objects.set_value(
                    "agent_harness_provider", AgentHarnessProvider.SUBSCRIPTION_OAUTH.value, FACTORY_OVERLAY
                )
                ConfigSetting.objects.set_value(_OAUTH_ROUTING, [_ACCOUNT], FACTORY_OVERLAY)
                (venue.root / "bin" / "pass").write_text(
                    '#!/bin/sh\nprintf "gpg: cannot open %s\\n" "$GNUPGHOME" >&2\nexit 2\n', encoding="utf-8"
                )
                only_model_check = patch.object(
                    box_probe, "collect", side_effect=lambda *, home: [box_probe_model.model_row()]
                )
                with only_model_check, pytest.raises(SystemExit) as exited:
                    call_command("box", "probe", stdout=out, stderr=err)
        finally:
            Credential.forget_resolved()

        assert exited.value.code == 1
        assert out.getvalue().startswith("model\tred\t")
        assert all(personal_path not in line for line in (*out.getvalue().splitlines(), *err.getvalue().splitlines()))
        assert all(personal_path not in record.getMessage() for record in caplog.records)
