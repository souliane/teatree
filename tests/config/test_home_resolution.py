# test-path: cross-cutting
"""The hard partition in the live resolver: a DB-home setting reads from the DB.

Every ``UserSettings`` field is DB-home: it resolves from ``ConfigSetting`` (global +
overlay rows) + the ``T3_*`` env layer, and an empty table resolves the dataclass
default. A DB-home key placed inside an ``overlays`` registry entry is dropped on
read (LOUD, never silent) — its sole home is a scoped ``ConfigSetting`` row.

Integration-first: real ``ConfigSetting`` rows against the real DB; the overlays
registry seeded into the committed control store (``control_store``).
"""

import logging

import pytest
from django.test import TestCase

from teatree.config import UserSettings, get_effective_settings
from teatree.core.models import ConfigSetting
from tests._control_store import ControlStore

from ._shared import _installed


def _drop_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if "DB-home settings" in r.getMessage()]


class TestDbHomeResolution(TestCase):
    @pytest.fixture(autouse=True)
    def _clear_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("T3_OVERLAY_NAME", raising=False)

    def test_db_is_the_sole_authority_for_a_db_home_field(self) -> None:
        # A DB row is the sole source; clearing it restores the dataclass default
        # (there is no tier beneath the DB for a DB-home key).
        ConfigSetting.objects.set_value("provision_max_concurrency", value=7)
        assert get_effective_settings().provision_max_concurrency == 7
        ConfigSetting.objects.clear("provision_max_concurrency")
        assert get_effective_settings().provision_max_concurrency == 0


class TestOverlayScopeLayering(TestCase):
    @pytest.fixture(autouse=True)
    def _clear_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("T3_OVERLAY_NAME", raising=False)
        self.monkeypatch = monkeypatch

    def test_overlay_db_row_for_mr_reminder_replaces_the_global_row_whole(self) -> None:
        ConfigSetting.objects.set_value("mr_reminder", value={"default_channel": "C_GLOBAL", "channels": {"a": "x"}})
        ConfigSetting.objects.set_value("mr_reminder", value={"default_channel": "C_OVERLAY"}, scope="my-overlay")
        self.monkeypatch.setenv("T3_OVERLAY_NAME", "my-overlay")
        reminder = get_effective_settings().mr_reminder
        assert reminder.default_channel == "C_OVERLAY"
        assert reminder.channels == ()


class TestDbHomeKeyInOverlayRegistryIsLoud:
    """The resolver WARNs (never silently drops) a DB-home key in an ``overlays`` registry entry.

    A DB-home key placed inside the registry entry (rather than a scoped
    ``ConfigSetting`` row) is dropped on read; with nothing beneath it the value has
    no effect, so the resolver surfaces the drop loud so the operator can migrate it.
    """

    def test_db_home_key_in_overlay_registry_warns(
        self, control_store: ControlStore, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.delenv("T3_REVIEW_SKILL", raising=False)
        monkeypatch.setenv("T3_OVERLAY_NAME", "my-overlay")
        control_store.set_setting("overlays", {"my-overlay": {"class": "x.y:Z", "review_skill": "registry-skill"}})
        with _installed("my-overlay"), caplog.at_level(logging.WARNING, logger="teatree.config"):
            settings = get_effective_settings()
        # The registry value is a DB-home key, so it is ignored on read — the loud drop WARN below
        # is the subject, and the shipped default is what the key resolves to.
        assert settings.review_skill == UserSettings().review_skill
        joined = "\n".join(_drop_warnings(caplog))
        assert "review_skill" in joined
        assert "my-overlay" in joined

    @pytest.mark.usefixtures("no_installed_overlays")
    def test_no_warning_when_overlay_registry_has_no_user_settings_keys(
        self, control_store: ControlStore, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.setenv("T3_OVERLAY_NAME", "my-overlay")
        control_store.set_setting("overlays", {"my-overlay": {"class": "x.y:Z"}})
        with caplog.at_level(logging.WARNING, logger="teatree.config"):
            get_effective_settings()
        assert _drop_warnings(caplog) == []


class TestEnvWinsOverDbHome(TestCase):
    @pytest.fixture(autouse=True)
    def _clear_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("T3_OVERLAY_NAME", raising=False)
        self.monkeypatch = monkeypatch

    def test_env_wins_over_db_home_default(self) -> None:
        self.monkeypatch.setenv("T3_REVIEW_SKILL", "env-skill")
        assert get_effective_settings().review_skill == "env-skill"


class TestSpeakAndMrReminderDbHome(TestCase):
    """``mr_reminder`` resolves from a global row."""

    @pytest.fixture(autouse=True)
    def _clear_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("T3_OVERLAY_NAME", raising=False)
        self.monkeypatch = monkeypatch

    def test_mr_reminder_resolves_from_db_row(self) -> None:
        ConfigSetting.objects.set_value("mr_reminder", value={"channels": {"acme/widget": "#widget-mrs"}})
        mr_reminder = get_effective_settings().mr_reminder
        assert mr_reminder.channels == (("acme/widget", "#widget-mrs"),)
