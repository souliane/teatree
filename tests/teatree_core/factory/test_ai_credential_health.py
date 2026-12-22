import os
from unittest.mock import patch

from django.db import DatabaseError
from django.test import TestCase

from teatree.core.factory.ai_credential_health import ai_credential_signals
from teatree.core.factory.operational_health import HealthStatus, collect_signals, read_health, reconcile_health
from teatree.core.models import ConfigSetting
from teatree.credential_config import LIST_SETTING, TokenKind
from teatree.credential_inventory import CACHE_TTL_SECONDS, InstanceCredential, instance_ai_credentials
from teatree.utils.secrets import SecretStoreError, read_pass, write_pass


class TestAiCredentialHealth(TestCase):
    def setUp(self) -> None:
        environment = patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        for variable in ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY"):
            os.environ.pop(variable, None)

    def _route(self, entry: str) -> None:
        ConfigSetting.objects.set_value(LIST_SETTING[TokenKind.OAUTH], [entry])

    def test_no_usable_credential_is_critical_and_read_health_is_red(self) -> None:
        collection = collect_signals()
        (signal,) = [signal for signal in collection.signals if signal.kind == "ai_credential"]
        assert (signal.fingerprint, signal.severity) == ("ai-credential-missing", "critical")
        assert "ai_credential_signals" not in collection.unread
        reconcile_health()
        assert read_health().status == HealthStatus.RED

    def test_where_secrets_are_mounted_the_remedy_names_the_files_the_instance_adds(self) -> None:
        with patch.dict(os.environ, {"FACTORY_SECRET_DIR": "/run/factory-secrets"}):
            said = InstanceCredential.remedy()

        assert "factory-model-login" in said
        assert "factory-model-api-key" in said
        assert "CLAUDE_CODE_OAUTH_TOKEN" in InstanceCredential.remedy()

    def test_a_configured_entry_that_does_not_read_is_named_without_its_cause_leaking_a_value(self) -> None:
        self._route("anthropic/broken/oauth")
        with patch("teatree.credential_inventory.read_pass", side_effect=SecretStoreError("keyring down")):
            (signal,) = ai_credential_signals().signals
        assert "anthropic/broken/oauth" in signal.summary

    def test_a_failed_database_read_is_unread_not_a_critical_signal(self) -> None:
        with patch(
            "teatree.core.factory.ai_credential_health.instance_ai_credentials", side_effect=DatabaseError("locked")
        ):
            collection = ai_credential_signals()
        assert (collection.signals, collection.unread) == ((), ("ai_credential_signals",))

    def test_the_store_is_read_once_per_ttl_and_every_time_when_fresh(self) -> None:
        write_pass("anthropic/work/oauth", "value")
        self._route("anthropic/work/oauth")
        with patch("teatree.credential_inventory.read_pass", wraps=read_pass) as reads:
            with patch("teatree.credential_inventory.time.monotonic", return_value=1000.0):
                instance_ai_credentials()
                instance_ai_credentials()
                assert reads.call_count == 1
                instance_ai_credentials(fresh=True)
                assert reads.call_count == 2
            with patch("teatree.credential_inventory.time.monotonic", return_value=1000.0 + CACHE_TTL_SECONDS + 1):
                instance_ai_credentials()
                assert reads.call_count == 3
