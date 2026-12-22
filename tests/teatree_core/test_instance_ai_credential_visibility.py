# test-path: cross-cutting
# Pins that every way of planting an instance AI credential is seen by the worker AND by every probe.
import io
import os
from contextlib import redirect_stdout
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase

from teatree.core.factory.ai_credential_health import ai_credential_signals
from teatree.core.models import ConfigSetting
from teatree.core.models.config_setting import GLOBAL_SCOPE
from teatree.credential_config import (
    LIST_SETTING,
    PassPathSelector,
    TokenKind,
    resolve_api_key_credential,
    resolve_subscription_credential,
)
from teatree.credential_inventory import CredentialState, InstanceCredential, instance_ai_credentials
from teatree.token_report import _configured
from teatree.utils.secrets import write_pass

PLANTED = "planted-credential-value"
OAUTH_ENV = "CLAUDE_CODE_OAUTH_TOKEN"
API_KEY_ENV = "ANTHROPIC_API_KEY"


class TestPlantedCredentialIsSeenEverywhere(TestCase):
    def setUp(self) -> None:
        environment = patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        for variable in (OAUTH_ENV, API_KEY_ENV):
            os.environ.pop(variable, None)

    def _plant_in_store(self, entry: str, kind: TokenKind, *, scope: str = GLOBAL_SCOPE) -> None:
        write_pass(entry, PLANTED)
        ConfigSetting.objects.set_value(LIST_SETTING[kind], [entry], scope=scope)

    def _assert_seen_everywhere(self, kind: TokenKind, *, source: str, entry: str, scope: str = GLOBAL_SCOPE) -> None:
        resolve = resolve_subscription_credential if kind is TokenKind.OAUTH else resolve_api_key_credential
        with patch("teatree.credential_refresh.AccountProber.read", return_value=None):
            assert resolve(scope=scope).resolve() == PLANTED
        assert InstanceCredential(kind, source, entry, CredentialState.OK) in instance_ai_credentials(fresh=True)
        assert ai_credential_signals().signals == ()
        output = io.StringIO()
        with redirect_stdout(output):
            call_command("credentials", "check")
        assert entry in output.getvalue()
        assert PLANTED not in output.getvalue()

    def test_global_oauth_list(self) -> None:
        self._plant_in_store("anthropic/work/oauth", TokenKind.OAUTH)
        self._assert_seen_everywhere(TokenKind.OAUTH, source="store", entry="anthropic/work/oauth")

    def test_overlay_scoped_oauth_list(self) -> None:
        self._plant_in_store("anthropic/team/oauth", TokenKind.OAUTH, scope="overlay-a")
        self._assert_seen_everywhere(TokenKind.OAUTH, source="store", entry="anthropic/team/oauth", scope="overlay-a")

    def test_api_key_list(self) -> None:
        self._plant_in_store("anthropic/metered/pool", TokenKind.API_KEY)
        self._assert_seen_everywhere(TokenKind.API_KEY, source="store", entry="anthropic/metered/pool")

    def test_an_entry_outside_the_anthropic_prefix(self) -> None:
        self._plant_in_store("team-a/claude-plan", TokenKind.OAUTH)
        self._assert_seen_everywhere(TokenKind.OAUTH, source="store", entry="team-a/claude-plan")

    def test_oauth_environment_token(self) -> None:
        os.environ[OAUTH_ENV] = PLANTED
        self._assert_seen_everywhere(TokenKind.OAUTH, source="env", entry=OAUTH_ENV)

    def test_api_key_environment_variable(self) -> None:
        os.environ[API_KEY_ENV] = PLANTED
        self._assert_seen_everywhere(TokenKind.API_KEY, source="env", entry=API_KEY_ENV)


class TestOneRoutingReader(TestCase):
    def test_a_path_the_selector_reports_reaches_the_report_and_the_inventory(self) -> None:
        write_pass("anthropic/injected/oauth", PLANTED)
        with patch.object(
            PassPathSelector, "scoped_paths", return_value=[(GLOBAL_SCOPE, "anthropic/injected/oauth")]
        ) as selector:
            report_accounts = {row.account for row in _configured() if row.kind is TokenKind.OAUTH}
            inventory_entries = {c.entry for c in instance_ai_credentials(fresh=True) if c.kind is TokenKind.OAUTH}
        assert selector.called
        assert "anthropic/injected/oauth" in report_accounts
        assert "anthropic/injected/oauth" in inventory_entries
