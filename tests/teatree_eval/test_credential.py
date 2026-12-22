"""The eval lane's credential seam: the provider decides, and in the container the host's forwarded var does."""

import datetime as dt
import os
from collections.abc import Generator
from contextlib import contextmanager
from unittest.mock import patch

import pytest
from django.db.utils import OperationalError
from django.test import TestCase
from django.utils import timezone

from teatree.config import AgentHarnessProvider
from teatree.core.models import AnthropicTokenUsage, ConfigSetting
from teatree.core.models.anthropic_token_usage import TokenHealthReading
from teatree.credential_config import resolve_subscription_credential
from teatree.eval.credential import resolve_eval_credential
from teatree.llm.credentials import AnthropicApiKeyCredential, AnthropicSubscriptionCredential, CredentialError
from teatree.llm.rate_limits import RateLimitSnapshot
from teatree.utils.eval_container import IN_CONTAINER_ENV_VAR

_OAUTH_SETTING = "anthropic_oauth_pass_paths"


def _snapshot() -> RateLimitSnapshot:
    return RateLimitSnapshot(
        organization_id="org-1",
        unified_5h_status="allowed",
        unified_5h_utilization=0.1,
        unified_5h_reset=None,
        unified_7d_status="allowed",
        unified_7d_utilization=0.1,
        unified_7d_reset=None,
        retry_after=None,
    )


class TestInContainerSniffsTheForwardedCredential(TestCase):
    """In-container the eval credential is read off the ONE var the host forwarded.

    Inside the ephemeral eval Docker container the SQLite DB has zero tables
    (never migrated), so both a ``ConfigSetting`` read and a settings read are a
    guaranteed crash rather than a degraded path. The host resolves the credential,
    ``export``s it (setting its own var and STRIPPING the conflicting one), and
    forwards that single var via ``docker run -e`` — so which var is present IS the
    host's choice, and sniffing it needs no config read and no forwarded knob.
    """

    @contextmanager
    def _in_container(self, **extra_env: str) -> Generator[None]:
        # A DB read that would raise exactly CI's crash ("no such table:
        # teatree_config_setting") proves the short-circuit never reaches it —
        # a raise here means the fix regressed, not that the DB was "empty".
        db_has_no_tables = OperationalError("no such table: teatree_config_setting")
        with (
            patch.dict(os.environ, {IN_CONTAINER_ENV_VAR: "1", **extra_env}, clear=True),
            patch("teatree.credential_config.ConfigSetting.objects.get_effective", side_effect=db_has_no_tables),
        ):
            yield

    def test_a_forwarded_oauth_token_resolves_the_subscription_credential(self) -> None:
        with self._in_container(CLAUDE_CODE_OAUTH_TOKEN="host-forwarded-oauth-token"):
            credential = resolve_eval_credential()
            assert isinstance(credential, AnthropicSubscriptionCredential)
            assert credential.resolve() == "host-forwarded-oauth-token", "the host-forwarded env var must win"

    def test_a_forwarded_api_key_resolves_the_metered_credential(self) -> None:
        with self._in_container(ANTHROPIC_API_KEY="host-forwarded-api-key"):
            credential = resolve_eval_credential()
            assert isinstance(credential, AnthropicApiKeyCredential)
            assert credential.resolve() == "host-forwarded-api-key"

    def test_the_sniff_ignores_a_stored_contradicting_provider(self) -> None:
        # The container's own config plane is unreadable, so the forwarded var — not a
        # provider pin — decides. A stored api_key provider must not flip a container
        # the host forwarded an OAuth token into.
        ConfigSetting.objects.set_value("agent_harness_provider", "api_key")
        with self._in_container(CLAUDE_CODE_OAUTH_TOKEN="host-forwarded-oauth-token"):
            assert isinstance(resolve_eval_credential(), AnthropicSubscriptionCredential)

    def test_outside_the_container_the_selector_still_runs_and_would_crash(self) -> None:
        # Control: WITHOUT the in-container marker, the same "no such table" DB
        # failure surfaces — proving the short-circuit above is container-gated,
        # not an accidental universal bypass of the selector.
        db_has_no_tables = OperationalError("no such table: teatree_config_setting")
        ConfigSetting.objects.set_value(_OAUTH_SETTING, ["anthropic/a/oauth"])
        with (
            patch.dict(os.environ, {}, clear=True),
            patch("teatree.credential_config.ConfigSetting.objects.get_effective", side_effect=db_has_no_tables),
            pytest.raises(OperationalError),
        ):
            resolve_subscription_credential()


class TestResolveEvalCredential(TestCase):
    """``resolve_eval_credential`` derives the eval lane's credential from the provider.

    THE single seam every eval chokepoint routes through — one provider change must
    switch the whole lane at once. With no provider pinned the eval lane rides the
    subscription OAuth token.
    """

    @pytest.fixture(autouse=True)
    def _isolate_config(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("T3_OVERLAY_NAME", raising=False)
        monkeypatch.delenv("T3_AGENT_HARNESS_PROVIDER", raising=False)

    def test_unpinned_provider_rides_the_subscription_oauth_token(self) -> None:
        credential = resolve_eval_credential()
        assert isinstance(credential, AnthropicSubscriptionCredential)
        assert credential.spec.env_var == "CLAUDE_CODE_OAUTH_TOKEN"
        assert credential.spec.conflicting_vars == ("ANTHROPIC_API_KEY",)

    def test_stored_api_key_provider_rides_the_api_key(self) -> None:
        ConfigSetting.objects.set_value("agent_harness_provider", "api_key")
        credential = resolve_eval_credential()
        assert isinstance(credential, AnthropicApiKeyCredential)
        assert credential.spec.env_var == "ANTHROPIC_API_KEY"
        assert credential.spec.conflicting_vars == ("CLAUDE_CODE_OAUTH_TOKEN",)

    def test_explicit_kind_wins_over_the_setting(self) -> None:
        ConfigSetting.objects.set_value("agent_harness_provider", "subscription_oauth")
        assert isinstance(resolve_eval_credential(kind=AgentHarnessProvider.API_KEY), AnthropicApiKeyCredential)

    def test_env_var_wins_over_the_store(self) -> None:
        ConfigSetting.objects.set_value("agent_harness_provider", "subscription_oauth")
        with patch.dict(os.environ, {"T3_AGENT_HARNESS_PROVIDER": "api_key"}):
            assert isinstance(resolve_eval_credential(), AnthropicApiKeyCredential)


class TestResolveEvalCredentialUsesActiveOverlayScope(TestCase):
    """The eval credential resolves at the ACTIVE OVERLAY's routing scope, not global.

    Regression for the harness gap: ``anthropic_oauth_pass_paths`` configured only at
    the active overlay's scope (``T3_OVERLAY_NAME``) with an EMPTY global list must still
    route the eval's subscription OAuth account — the resolver reads the active overlay
    from the env and the selector's overlay→global fallback finds the overlay list.
    Pre-fix the eval resolver defaulted to ``GLOBAL_SCOPE`` regardless of the active
    overlay, so the empty global list left ``resolve()`` failing loud even though the
    per-overlay routing was configured.
    """

    @pytest.fixture(autouse=True)
    def _isolate_config(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("T3_AGENT_HARNESS_PROVIDER", raising=False)

    def test_overlay_scoped_routing_resolves_when_global_is_empty(self) -> None:
        # anthropic_oauth_pass_paths set ONLY at the overlay scope; the global list is empty.
        ConfigSetting.objects.set_value(_OAUTH_SETTING, ["anthropic/t3-teatree/oauth"], scope="t3-teatree")
        with (
            patch.dict(os.environ, {"T3_OVERLAY_NAME": "t3-teatree"}, clear=True),
            patch("teatree.llm.credentials.read_pass", side_effect=lambda path: f"oauth-token-for::{path}"),
            patch("teatree.credential_config.read_rate_limits", return_value=_snapshot()),
        ):
            resolved = resolve_eval_credential().resolve()
        assert resolved == "oauth-token-for::anthropic/t3-teatree/oauth", (
            "the eval credential must route the overlay-scoped OAuth account, not fail on the empty global list"
        )

    def test_no_active_overlay_still_resolves_the_global_list(self) -> None:
        # Control: with no active overlay the global routing list is used unchanged.
        ConfigSetting.objects.set_value(_OAUTH_SETTING, ["anthropic/global/oauth"])
        with (
            patch.dict(os.environ, {}, clear=True),
            patch("teatree.llm.credentials.read_pass", side_effect=lambda path: f"oauth-token-for::{path}"),
            patch("teatree.credential_config.read_rate_limits", return_value=_snapshot()),
        ):
            resolved = resolve_eval_credential().resolve()
        assert resolved == "oauth-token-for::anthropic/global/oauth"

    def test_no_active_overlay_auto_resolves_the_overlay_only_account(self) -> None:
        # The headline fix: NO active overlay + routing configured ONLY at an overlay scope
        # + an EMPTY global list. A bare eval must auto-resolve the overlay-scoped account
        # via the cross-scope fallback — no manual CLAUDE_CODE_OAUTH_TOKEN export.
        ConfigSetting.objects.set_value(_OAUTH_SETTING, ["anthropic/t3-teatree/oauth"], scope="t3-teatree")
        with (
            patch.dict(os.environ, {}, clear=True),  # no T3_OVERLAY_NAME → the request scope is GLOBAL
            patch("teatree.llm.credentials.read_pass", side_effect=lambda path: f"oauth-token-for::{path}"),
            patch("teatree.credential_config.read_rate_limits", return_value=_snapshot()),
        ):
            resolved = resolve_eval_credential().resolve()
        assert resolved == "oauth-token-for::anthropic/t3-teatree/oauth", (
            "a bare eval (no active overlay) must route the overlay-scoped OAuth account, not fail loud"
        )

    def test_nothing_configured_anywhere_fails_loud_naming_the_setting(self) -> None:
        # The fail-loud contract is preserved: with NO OAuth account in any scope, a bare
        # eval still fails loud naming the setting to configure — never a dead default.
        with (
            patch.dict(os.environ, {}, clear=True),
            patch("teatree.llm.credentials.read_pass", return_value=""),
            pytest.raises(CredentialError) as caught,
        ):
            resolve_eval_credential().resolve()
        assert _OAUTH_SETTING in str(caught.value), "the loud error names anthropic_oauth_pass_paths to configure"


class TestAMeteredPinIsGatedWhileALoginCanServe(TestCase):
    _LOGIN = "anthropic/login/oauth"

    @pytest.fixture(autouse=True)
    def _isolate_config(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for name in ("T3_OVERLAY_NAME", "T3_AGENT_HARNESS_PROVIDER", "CLAUDE_CODE_OAUTH_TOKEN"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setattr("teatree.llm.credentials.read_pass", lambda path: f"token::{path}")

    def _pin_the_installation_to_the_api_key(self) -> None:
        ConfigSetting.objects.set_value("agent_harness_provider", "api_key")

    def _route_a_login(self, *, week: float) -> None:
        ConfigSetting.objects.set_value(_OAUTH_SETTING, [self._LOGIN])
        reading = TokenHealthReading(
            organization_id="org-login",
            utilization_5h=0.1,
            utilization_7d=week,
            status_5h="allowed",
            status_7d="allowed",
            reset_5h=None,
            reset_7d=timezone.now() + dt.timedelta(days=3),
        )
        AnthropicTokenUsage.objects.record(self._LOGIN, reading, now=timezone.now())

    def test_the_installation_pin_rides_the_subscription_while_a_login_has_room(self) -> None:
        self._pin_the_installation_to_the_api_key()
        self._route_a_login(week=0.2)

        assert isinstance(resolve_eval_credential(), AnthropicSubscriptionCredential)

    def test_the_installation_pin_holds_once_every_login_is_spent(self) -> None:
        self._pin_the_installation_to_the_api_key()
        self._route_a_login(week=1.0)

        assert isinstance(resolve_eval_credential(), AnthropicApiKeyCredential)

    def test_a_persons_explicit_choice_of_the_key_is_honoured_while_a_login_has_room(self) -> None:
        self._route_a_login(week=0.2)

        with self.assertLogs("teatree.eval.credential", level="INFO") as logged:
            credential = resolve_eval_credential(kind=AgentHarnessProvider.API_KEY)

        assert isinstance(credential, AnthropicApiKeyCredential)
        assert "a person's own choice" in "\n".join(logged.output)

    def test_the_per_run_flag_pin_on_the_environment_tier_is_a_persons_choice(self) -> None:
        self._route_a_login(week=0.2)

        with patch.dict(os.environ, {"T3_AGENT_HARNESS_PROVIDER": "api_key"}):
            assert isinstance(resolve_eval_credential(), AnthropicApiKeyCredential)
