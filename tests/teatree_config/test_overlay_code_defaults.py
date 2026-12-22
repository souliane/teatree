# test-path: mirror
"""The overlay-code-default registration seam.

Pure-logic unit coverage of the inverted-dependency seam: the unregistered
default fails safe to ``{}``, an empty overlay name short-circuits, and a
registered provider is consulted. The promoted-key set is pinned against the
live ``OverlayConfig`` / ``UserSettings`` fields so a key can never be promoted
without a backing field on both sides.
"""

import dataclasses
import logging
import tomllib
from unittest.mock import patch

import pytest

import teatree.config.overlay_code_defaults as seam
from teatree.config import cold_reader
from teatree.config.cold_defaults import DEFAULTS_TOML, flatten_settings_table
from teatree.config.cold_reader import SettingRead
from teatree.config.control_database import REACH_SETTINGS
from teatree.config.overlay_code_defaults import (
    PROMOTED_OVERLAY_CODE_DEFAULT_KEYS,
    _unregistered_provider,
    cold_bot_authored_repo_slugs,
    cold_close_trailer_banned_namespaces,
    cold_overlay_code_defaults,
    overlay_code_defaults,
    register_overlay_code_default_provider,
)
from teatree.config.settings import UserSettings
from teatree.core.overlay import OverlayConfig
from teatree.seam_default import overlay_settings as built_in_settings
from tests._control_store import ControlStore
from tests._declared_repos import BOT_ACTIONS, entry, pin_row, row_of


def test_unregistered_provider_returns_empty() -> None:
    assert _unregistered_provider("t3-teatree") == {}


def test_empty_overlay_name_short_circuits() -> None:
    assert overlay_code_defaults("") == {}


def test_register_swaps_the_active_provider() -> None:
    original = seam._provider
    try:
        register_overlay_code_default_provider(lambda name: {"review_skill": f"from-{name}"})
        assert overlay_code_defaults("my-overlay") == {"review_skill": "from-my-overlay"}
    finally:
        register_overlay_code_default_provider(original)


def test_promoted_keys_are_all_overlay_config_and_user_settings_fields() -> None:
    user_fields = {f.name for f in dataclasses.fields(UserSettings)}
    overlay_fields = set(OverlayConfig.model_fields)
    assert user_fields >= PROMOTED_OVERLAY_CODE_DEFAULT_KEYS
    assert overlay_fields >= PROMOTED_OVERLAY_CODE_DEFAULT_KEYS


def test_every_promoted_code_default_equals_the_shipped_file_value() -> None:
    # The provider hands the resolver EVERY promoted key off the OverlayConfig class
    # default, declared or not, and that tier sits ABOVE `defaults.toml` — so with any
    # overlay active the file's value for these nine keys is never the one in force.
    # `test_declared_default_base.py` exempts them from its no-unapproved-divergence guard, and
    # unlike the AUTONOMY exemption beside it nothing bounded that hole: a maintainer
    # moving the file's value for one of them ships a value the box does not read, with
    # no test going red. This is the bound — the two sources agree by construction or this
    # fails.
    shipped = flatten_settings_table(tomllib.loads(DEFAULTS_TOML.read_text(encoding="utf-8"))["teatree"])
    config = OverlayConfig()
    drift = {
        key: (getattr(config, key), shipped[key])
        for key in sorted(PROMOTED_OVERLAY_CODE_DEFAULT_KEYS)
        if getattr(config, key) != shipped[key]
    }
    assert not drift, f"the overlay code default outranks a shipped value it disagrees with: {drift}"


@pytest.mark.usefixtures("on_the_built_in_overlay")
class TestColdRead:
    """The tier a PreToolUse hook sees, where no provider is ever registered.

    ``build_and_register`` runs at ``teatree.core.overlay_loader`` import time, which
    a cold hook never reaches — so without this read the tier is structurally absent
    there and a declaration in ``overlay_settings.py`` cannot reach the gate that
    reads it. ``t3-teatree`` is the installed overlay every core run has; the core suite's own test overlay does not
    sit beside an ``overlay_settings`` module, so these read under the built-in overlay's real entry point.
    """

    def test_declared_constant_is_read_without_the_provider(self) -> None:
        assert cold_overlay_code_defaults("t3-teatree")["review_skill"] == built_in_settings.REVIEW_SKILL

    def test_an_undeclared_key_is_absent_rather_than_defaulted(self) -> None:
        assert "mr_title_regex" not in cold_overlay_code_defaults("t3-teatree")

    def test_only_promoted_keys_are_read(self) -> None:
        assert set(cold_overlay_code_defaults("t3-teatree")) <= PROMOTED_OVERLAY_CODE_DEFAULT_KEYS

    def test_an_unknown_overlay_fails_safe_to_empty(self) -> None:
        assert cold_overlay_code_defaults("no-such-overlay") == {}

    def test_the_registered_provider_still_wins(self) -> None:
        original = seam._provider
        try:
            register_overlay_code_default_provider(lambda name: {"review_skill": "from-provider"})
            assert overlay_code_defaults("t3-teatree") == {"review_skill": "from-provider"}
        finally:
            register_overlay_code_default_provider(original)

    def test_the_cold_read_backs_an_unregistered_provider(self) -> None:
        original = seam._provider
        try:
            register_overlay_code_default_provider(_unregistered_provider)
            assert overlay_code_defaults("t3-teatree")["review_skill"] == built_in_settings.REVIEW_SKILL
        finally:
            register_overlay_code_default_provider(original)


class TestABrokenSettingsModuleIsAudible:
    """A settings module that stopped importing takes its declarations down QUIETLY.

    Both tiers fail safe to ``{}`` and the resolver then serves the shipped default, so an
    overlay declaring ``mr_title_regex`` gets an inert gate — the exact harm the
    module docstring names as the reason the cold read exists. The empty return is right;
    the silence is what leaves nobody able to tell an undeclared key from a broken one.
    """

    def test_an_import_failure_is_logged_with_the_overlay_and_the_module(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        def _explode(module_path: str) -> object:
            raise ModuleNotFoundError(module_path)

        monkeypatch.setattr(seam, "import_module", _explode)
        with caplog.at_level(logging.WARNING, logger=seam.__name__):
            assert cold_overlay_code_defaults("t3-teatree") == {}
        assert "t3-teatree" in caplog.text
        assert seam.OVERLAY_SETTINGS_MODULE_LEAF in caplog.text

    def test_an_overlay_with_no_entry_point_stays_quiet(self, caplog: pytest.LogCaptureFixture) -> None:
        # Control: an overlay this box does not have declared nothing to lose. Warning on
        # it would make the signal noise, and the noise is what gets muted.
        with caplog.at_level(logging.WARNING, logger=seam.__name__):
            assert cold_overlay_code_defaults("no-such-overlay") == {}
        assert caplog.text == ""


class TestColdBotAuthoredRepoSlugs:
    """The factory's own repositories the raw-create gate reads from the ``repos`` row without Django."""

    def test_the_rows_marked_factory_own_are_read(self, monkeypatch: pytest.MonkeyPatch) -> None:
        pin_row(
            monkeypatch,
            row_of(
                entry("private-repo", "example-org/Private-Repo", actions=list(BOT_ACTIONS)),
                entry("other", "example-org/other"),
            ),
        )
        assert cold_bot_authored_repo_slugs() == frozenset({"example-org/private-repo"})

    def test_a_row_marking_none_answers_empty_not_unknown(self, monkeypatch: pytest.MonkeyPatch) -> None:
        pin_row(monkeypatch, None)
        assert cold_bot_authored_repo_slugs() == frozenset()

    def test_a_store_that_cannot_be_read_is_unknown(self, monkeypatch: pytest.MonkeyPatch) -> None:
        pin_row(monkeypatch, None, readable=False)
        assert cold_bot_authored_repo_slugs() is None


class TestColdCloseTrailerBannedNamespaces:
    """The namespaces the hooks refuse a closing keyword in, read from the stored overlays row without Django."""

    def test_the_installed_overlays_row_entry_is_read(self, control_store: ControlStore) -> None:
        control_store.set_setting(
            "overlays",
            {"t3-teatree": {"close_trailer_banned_namespaces": ["eng-group/*", "acme/*"]}, "t3-other": {}},
        )
        assert cold_close_trailer_banned_namespaces() == ["eng-group/*", "acme/*"]

    def test_the_warm_overlay_config_reads_the_same_namespaces(self, control_store: ControlStore) -> None:
        control_store.set_setting("overlays", {"t3-teatree": {"close_trailer_banned_namespaces": ["eng-group/*"]}})
        warm = OverlayConfig(overlay_name="t3-teatree").close_trailer_banned_namespaces
        assert warm == cold_close_trailer_banned_namespaces() == ["eng-group/*"]

    def test_an_entry_for_an_overlay_that_is_not_installed_is_not_read(self, control_store: ControlStore) -> None:
        control_store.set_setting("overlays", {"t3-other": {"close_trailer_banned_namespaces": ["eng-group/*"]}})
        assert cold_close_trailer_banned_namespaces() == []

    def test_a_store_without_the_row_declares_none(self, control_store: ControlStore) -> None:
        assert cold_close_trailer_banned_namespaces() == []
        control_store.set_setting("overlays", {"t3-teatree": {"brand_title": "Demo"}})
        assert cold_close_trailer_banned_namespaces() == []

    def test_no_control_database_is_unknown(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for setting in REACH_SETTINGS:
            monkeypatch.delenv(setting, raising=False)
        assert cold_close_trailer_banned_namespaces() is None

    def test_a_store_that_cannot_be_read_is_unknown(self, control_store: ControlStore) -> None:
        control_store.set_setting("overlays", {"t3-teatree": {"close_trailer_banned_namespaces": ["eng-group/*"]}})
        with patch.object(cold_reader, "read_setting_confirmed", return_value=SettingRead(None, readable=False)):
            assert cold_close_trailer_banned_namespaces() is None
