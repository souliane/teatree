"""``load_config`` (DB-home) + DB-tier settings resolution.

Every ``UserSettings`` field is DB-home: ``load_config`` reads no file, so
``.user`` is always the dataclass defaults and ``.raw`` carries only the
``overlays`` / ``e2e_repos`` registries (read from the DB). Effective values
resolve from the ``ConfigSetting`` store + the ``T3_*`` env layer via
``get_effective_settings`` — the contract these tests exercise.
"""

from pathlib import Path

import pytest
from django.test import TestCase

from teatree.config import get_effective_settings, handover_mirror_path, load_config
from teatree.config.settings import UserSettings
from teatree.core.models import ConfigSetting
from tests._control_store import ControlStore
from tests._owner_aliases import register_owner_aliases


def test_load_config_user_is_dataclass_defaults() -> None:
    assert load_config().user == UserSettings()


def test_load_config_raw_carries_db_registries(control_store: ControlStore) -> None:
    control_store.set_settings(
        {
            "overlays": {"db-overlay": {"class": "dbpkg.settings"}},
            "e2e_repos": {"myrepo": {"url": "git@x:r.git"}},
        }
    )
    raw = load_config().raw
    assert raw["overlays"] == {"db-overlay": {"class": "dbpkg.settings"}}
    assert raw["e2e_repos"] == {"myrepo": {"url": "git@x:r.git"}}


class TestDbTierDefaults(TestCase):
    """With an empty ``ConfigSetting`` store, every DB-home field resolves to its default."""

    @pytest.fixture(autouse=True)
    def _clear_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("T3_OVERLAY_NAME", raising=False)

    def test_security_gate_defaults(self) -> None:
        assert get_effective_settings().snapshot_baseline_gate_enabled is True

    def test_loop_and_list_defaults(self) -> None:
        settings = get_effective_settings()
        assert settings.user_identity_aliases == []

    def test_quiescing_defaults_off(self) -> None:
        assert get_effective_settings().worker_quiescing is False

    def test_issue_implementer_defaults(self) -> None:
        settings = get_effective_settings()
        assert settings.provision_max_concurrency == 0


def test_handover_mirror_path_defaults_under_xdg_data(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # The mirror lives under the SHARED data dir (bind-mounted), not the XDG state dir.
    monkeypatch.delenv("T3_OVERLAY_NAME", raising=False)
    monkeypatch.delenv("T3_DATA_DIR", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    assert handover_mirror_path() == tmp_path / "data" / "teatree" / "handover" / "latest.md"


class TestDbTierGlobalResolution(TestCase):
    """DB-home settings resolve from a GLOBAL-scope ``ConfigSetting`` row."""

    @pytest.fixture(autouse=True)
    def _clear_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("T3_OVERLAY_NAME", raising=False)

    def test_user_identity_aliases_db(self) -> None:
        register_owner_aliases(*["alice.work", "souliane", "alice.example"])
        assert get_effective_settings().user_identity_aliases == ["alice.work", "souliane", "alice.example"]


class TestEnvOverrides(TestCase):
    """The ``T3_*`` env layer is the highest tier — it wins over the DB-home default."""

    @pytest.fixture(autouse=True)
    def _clear_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("T3_OVERLAY_NAME", raising=False)
        self.monkeypatch = monkeypatch

    def test_review_skill_env_applies(self) -> None:
        self.monkeypatch.setenv("T3_REVIEW_SKILL", "env-skill")
        assert get_effective_settings().review_skill == "env-skill"


class TestDbRowResolution(TestCase):
    """A stored value resolves through the ``ConfigSetting`` store; a corrupt value raises loud."""

    @pytest.fixture(autouse=True)
    def _clear_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("T3_REVIEW_SKILL", raising=False)
        monkeypatch.delenv("T3_OVERLAY_NAME", raising=False)

    def test_global_db_row_reflects(self) -> None:
        ConfigSetting.objects.set_value("review_skill", "first-skill")
        assert get_effective_settings().review_skill == "first-skill"
        ConfigSetting.objects.set_value("review_skill", "second-skill")
        assert get_effective_settings().review_skill == "second-skill"

    def test_corrupt_db_value_raises_loud_on_read(self) -> None:
        ConfigSetting.objects.create(key="provision_max_concurrency", scope="", value="garbage")
        with pytest.raises(ValueError, match="provision_max_concurrency"):
            get_effective_settings()
