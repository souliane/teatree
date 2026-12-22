# test-path: cross-cutting
"""The cold-hook bool readers resolve from the DB store (config-unify PR3).

``hooks/scripts/teatree_settings`` is the shared ``<flag>`` adapter every hook-leaf
gate reads its kill-switch through. A gate flag resolves from the control database's
``ConfigSetting`` store via the Django-free ``teatree.config.cold_reader``, then the
per-setting default.

These integration tests seed a REAL ``teatree_config_setting`` row (JSON-typed values)
into the committed control store and read it back through the LIVE
``teatree_bool_setting`` — no mocks of the read path, so the fail-open and
DB-resolution behaviour is exercised against an actual database. A missing/unreadable
DB row must fall to the per-setting default, so a gate never silently changes its
verdict.
"""

from pathlib import Path
from types import ModuleType

import pytest

from hooks.scripts import teatree_settings
from teatree.config.control_database import URL_SETTING
from tests._control_db_faults import UNREACHABLE_CONTROL_DB_URL
from tests._control_store import ControlStore
from tests._test_home import home_under


@pytest.fixture
def settings_module(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> ModuleType:
    """The live ``teatree_settings`` adapter with ``$HOME`` at a clean tmp dir.

    Clearing ``XDG_DATA_HOME`` keeps the cold reader's data-dir lookups under the isolated
    ``$HOME``, so DB-resolution assertions are not masked by stray host config.
    """
    home = home_under(tmp_path)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    return teatree_settings


class TestFailOpenParity:
    """A missing/unreadable DB row falls to the per-setting default."""

    def test_db_row_missing_returns_default(self, settings_module: ModuleType, control_store: ControlStore) -> None:
        control_store.set_setting("some_other_key", value=True)
        assert settings_module.teatree_bool_setting("foreign_branch_push_gate_enabled") is True

    def test_a_stored_row_overrides_the_default(self, settings_module: ModuleType, control_store: ControlStore) -> None:
        control_store.set_setting("foreign_branch_push_gate_enabled", value=False)
        assert settings_module.teatree_bool_setting("foreign_branch_push_gate_enabled") is False

    def test_unreachable_store_returns_default(
        self, settings_module: ModuleType, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(URL_SETTING, UNREACHABLE_CONTROL_DB_URL)
        assert settings_module.teatree_bool_setting("foreign_branch_push_gate_enabled") is True


class TestNonTeatreeSection:
    """Only the ``teatree`` section maps to a DB scope; any other section has none."""

    def test_other_section_missing_returns_default(self, settings_module: ModuleType) -> None:
        assert settings_module.section_bool_setting("mysection", "foreign_branch_push_gate_enabled") is True
