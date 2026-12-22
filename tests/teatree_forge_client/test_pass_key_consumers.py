"""Every credential consumer honours DB-routed ``*_pass_key`` rows."""

import logging

import pytest
from django.test import TestCase

from teatree.agent_sandbox import bot_forge_read
from teatree.config.credential_pass_key import PassKeyResolution, PassKeySource
from teatree.core.models import ConfigSetting
from teatree.forge_client import gitlab_client
from teatree.forge_identity import ladder
from teatree.forge_writer.probe import boundary
from teatree.seam_default import credentials
from teatree.secret_store import pass_store
from teatree.slack_bot import slack_client
from teatree.ticket_database import shared_db_login


class TestDbOnlyPassKeyConsumers(TestCase):
    def setUp(self) -> None:
        self.monkeypatch = __import__("pytest").MonkeyPatch()
        self.addCleanup(self.monkeypatch.undo)
        self.secrets: dict[str, str] = {}
        self.monkeypatch.setattr(
            pass_store, "pass_or_default", lambda entry, default="": self.secrets.get(entry, default)
        )

    def _route(self, credential: str, entry: str, secret: str) -> None:
        ConfigSetting.objects.set_value(f"{credential}_pass_key", entry, scope="t3-teatree")
        self.secrets[entry] = secret

    def test_every_bot_token_reader_uses_the_bound_overlay_route(self) -> None:
        ConfigSetting.objects.set_value("gitlab_factory_bot_token_pass_key", "venue/bot", scope="t3-teatree")
        self.monkeypatch.setattr(
            "teatree.core.overlays.forge_credential_provider.read_pass",
            lambda entry: {"venue/bot": "bot-secret"}.get(entry, ""),
        )

        assert [
            reader()
            for reader in (
                bot_forge_read.factory_bot_token,
                boundary.factory_bot_token,
                lambda: ladder.bot_credential().token,
            )
        ] == ["bot-secret"] * 3

    def test_live_gitlab_client_uses_the_bound_overlay_route(self) -> None:
        self._route("gitlab_token", "venue/gitlab", "gitlab-secret")

        assert gitlab_client._gitlab_token() == "gitlab-secret"

    def test_shared_db_uses_the_bound_overlay_route(self) -> None:
        self.secrets["dev/psql"] = "legacy secret"
        self._route("dev_db_password", "venue/dev-db", "db secret")

        assert shared_db_login.factory_superuser_password() == "db secret"

    def test_shared_db_keeps_the_intentional_local_fallback(self) -> None:
        assert shared_db_login.factory_superuser_password() == "postgres"


class TestUnavailablePassKeyRoute:
    @pytest.fixture(autouse=True)
    def _no_pass_read(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.pass_reads: list[str] = []
        monkeypatch.setattr(
            pass_store,
            "pass_or_default",
            lambda entry, default="": self.pass_reads.append(entry) or default,
        )

    @pytest.mark.parametrize("source", [PassKeySource.UNSET, PassKeySource.UNREADABLE])
    def test_empty_route_never_calls_pass_and_names_setting_and_source(
        self,
        source: PassKeySource,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        resolution = PassKeyResolution("gitlab_token_pass_key", "", source)
        monkeypatch.setattr(credentials.OverlayConfig, "resolve_pass_key", lambda _self, _name: resolution)

        with caplog.at_level(logging.WARNING, logger=credentials.__name__):
            assert credentials.read_factory_secret("gitlab_token") == ""

        assert self.pass_reads == []
        assert "gitlab_token_pass_key" in caplog.text
        assert source.value in caplog.text

    def test_live_consumers_fail_closed_without_reading_an_unset_pass_entry(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        def unresolved(_self: object, credential: str) -> PassKeyResolution:
            return PassKeyResolution(f"{credential}_pass_key", "", PassKeySource.UNSET)

        monkeypatch.setattr(credentials.OverlayConfig, "resolve_pass_key", unresolved)

        assert gitlab_client._gitlab_token() == ""
        assert slack_client._slack_token() == ""
        assert shared_db_login.factory_superuser_password() == "postgres"
        assert self.pass_reads == []

    def test_shared_db_never_turns_an_unreadable_route_into_the_local_password(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            credentials.OverlayConfig,
            "resolve_pass_key",
            lambda _self, credential: PassKeyResolution(f"{credential}_pass_key", "", PassKeySource.UNREADABLE),
        )

        with pytest.raises(RuntimeError, match=r"dev_db_password_pass_key.*config store unreadable"):
            shared_db_login.factory_superuser_password()

        assert self.pass_reads == []

    def test_shared_db_propagates_a_pass_store_read_failure(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            credentials.OverlayConfig,
            "resolve_pass_key",
            lambda _self, credential: PassKeyResolution(
                f"{credential}_pass_key", "venue/dev-db", PassKeySource.OVERLAY_DB
            ),
        )
        monkeypatch.setattr(
            pass_store,
            "pass_or_default",
            lambda _entry, default="": (_ for _ in ()).throw(RuntimeError("gpg failed")),
        )

        with pytest.raises(RuntimeError, match="gpg failed"):
            shared_db_login.factory_superuser_password()
