# test-path: cross-cutting
"""Per-overlay override machinery under the DB partition.

A DB-home setting is per-overlay overridable via a ``ConfigSetting`` row scoped to
the overlay (``scope=<overlay name>``). The resolution chain (later wins): env ->
overlay-scoped DB row -> global DB row -> dataclass default. A DB-home key placed
inside an ``overlays`` registry entry is parsed by discovery but dropped on read
(its sole home is a scoped ``ConfigSetting`` row).

Integration-first per the Test-Writing Doctrine: DB-home overrides via the real
``ConfigSetting`` store asserted through ``get_effective_settings``; the overlays
registry seeded into the committed control store (``control_store``).
"""

import pytest
from django.test import TestCase

from teatree.config import get_effective_settings
from teatree.core.models import ConfigSetting
from tests._control_store import ControlStore


class TestOverlayRegistryParsing:
    """A DB-home key placed in an ``overlays`` registry entry is dropped on read."""

    @pytest.mark.usefixtures("no_installed_overlays")
    def test_db_home_key_in_registry_entry_is_dropped_on_read(
        self, control_store: ControlStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A DB-home key inside the overlays registry entry is IGNORED on read (its
        # home is a scoped ConfigSetting row); with none the dataclass default stands.
        monkeypatch.setenv("T3_OVERLAY_NAME", "looseshell")
        control_store.set_setting(
            "overlays", {"looseshell": {"class": "x.y:Z", "snapshot_baseline_gate_enabled": False}}
        )
        assert get_effective_settings().snapshot_baseline_gate_enabled is True

    @pytest.mark.usefixtures("no_installed_overlays")
    def test_str_registry_entry_value_is_dropped_on_read(
        self, control_store: ControlStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("T3_OVERLAY_NAME", "client")
        control_store.set_setting("overlays", {"client": {"class": "x.y:Z", "dream_umbrella_url": "from-toml"}})
        assert get_effective_settings().dream_umbrella_url == ""


class TestOverlayDbHomeOverrides(TestCase):
    """DB-home per-overlay overrides via an overlay-scoped ``ConfigSetting`` row.

    A row scoped to the active overlay beats the global DB row; the active overlay
    is resolved from ``T3_OVERLAY_NAME``.
    """

    @pytest.fixture(autouse=True)
    def _config(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("T3_OVERLAY_NAME", raising=False)
        self.monkeypatch = monkeypatch

    def _activate(self) -> None:
        self.monkeypatch.setenv("T3_OVERLAY_NAME", "my-overlay")

    def test_overlay_scoped_str_setting_wins_over_global(self) -> None:
        ConfigSetting.objects.set_value("review_skill", "ac")
        ConfigSetting.objects.set_value("review_skill", "xp", scope="my-overlay")
        self._activate()
        assert get_effective_settings().review_skill == "xp"

    def test_env_var_beats_overlay_scoped_db_row(self) -> None:
        ConfigSetting.objects.set_value("review_skill", "db-skill", scope="my-overlay")
        self.monkeypatch.setenv("T3_REVIEW_SKILL", "env-skill")
        self._activate()
        assert get_effective_settings().review_skill == "env-skill"

    def test_overlay_inherits_global_db_when_no_scoped_row(self) -> None:
        ConfigSetting.objects.set_value("review_skill", "global-skill")
        self._activate()
        assert get_effective_settings().review_skill == "global-skill"

    def test_overlay_can_override_a_gate_switch(self) -> None:
        ConfigSetting.objects.set_value("snapshot_baseline_gate_enabled", value=False, scope="my-overlay")
        self._activate()
        assert get_effective_settings().snapshot_baseline_gate_enabled is False

    def test_overlay_can_override_a_str_setting(self) -> None:
        ConfigSetting.objects.set_value("dream_umbrella_url", "per-overlay", scope="my-overlay")
        self._activate()
        assert get_effective_settings().dream_umbrella_url == "per-overlay"

    def test_overlay_can_override_mr_title_regex(self) -> None:
        ConfigSetting.objects.set_value("mr_title_regex", r"^JIRA-\d+: .+", scope="my-overlay")
        self._activate()
        assert get_effective_settings().mr_title_regex == r"^JIRA-\d+: .+"


class TestAliasScopeGroupsMerge(TestCase):
    """Canonically-equivalent scope groups MERGE for the active overlay.

    Rows may be scoped under the short alias (``my``) or the ``t3-``-prefixed
    entry-point name (``t3-my``). Both address the same overlay, so the resolver
    unions them; on a key collision the exact-name row wins over an alias row.
    """

    @pytest.fixture(autouse=True)
    def _config(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("T3_OVERLAY_NAME", "t3-my")

    def test_alias_scoped_rows_merge_with_exact_scoped_rows(self) -> None:
        ConfigSetting.objects.set_value("review_skill", "xp", scope="t3-my")
        ConfigSetting.objects.set_value("dream_umbrella_url", "grp-umbrella", scope="my")
        settings = get_effective_settings()
        assert settings.review_skill == "xp"
        assert settings.dream_umbrella_url == "grp-umbrella"

    def test_exact_scope_wins_over_alias_scope_on_collision(self) -> None:
        ConfigSetting.objects.set_value("review_skill", "exact", scope="t3-my")
        ConfigSetting.objects.set_value("review_skill", "alias", scope="my")
        assert get_effective_settings().review_skill == "exact"

    def test_alias_only_rows_resolve_when_exact_group_also_exists(self) -> None:
        ConfigSetting.objects.set_value("review_skill", "xp", scope="my")
        ConfigSetting.objects.set_value("dream_umbrella_url", "exact-umbrella", scope="t3-my")
        settings = get_effective_settings()
        assert settings.review_skill == "xp"
        assert settings.dream_umbrella_url == "exact-umbrella"
