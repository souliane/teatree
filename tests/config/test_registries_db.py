# test-path: cross-cutting
"""DB-home ``overlays`` / ``e2e_repos`` registries off the cold ``ConfigSetting`` store.

The two NON-``UserSettings`` config tables read directly off ``config.raw`` — the
``overlays`` overlay-definition registry (``discover_overlays``) and the
``e2e_repos`` registry (``load_e2e_repos``) — are DB-home.
``load_config._inject_db_registries`` reads each as one JSON-dict row via the
Django-free ``cold_reader`` and populates ``raw[key]``, so every existing reader is
untouched and an install with no config file still discovers its overlays + e2e repos.

Integration-first: the committed control store the cold path reads through
the control database URL, no mocks beyond ``entry_points`` (installed overlay packages
would otherwise leak into discovery). ``_isolate_env`` (conftest) clears the URL so each
test seeds its own store.
"""

import pytest

from teatree.config import cold_db, discover_overlays, load_config, override_read_health
from teatree.config.control_database import URL_SETTING
from teatree.config.loader import load_e2e_repos
from tests._control_db_faults import UNREACHABLE_CONTROL_DB_URL, table_locked_exclusively
from tests._control_store import ControlStore

from ._shared import _installed

_LOCK_HELD_SECONDS = 0.4


def test_discover_overlays_from_db_registry(control_store: ControlStore) -> None:
    control_store.set_setting("overlays", {"db-overlay": {"class": "dbpkg.settings"}})

    with _installed("db-overlay"):
        result = discover_overlays()

    by_name = {e.name: e for e in result}
    assert "db-overlay" in by_name
    assert by_name["db-overlay"].overlay_class == "dbpkg.settings"


def test_load_e2e_repos_from_db_registry(control_store: ControlStore) -> None:
    control_store.set_setting("e2e_repos", {"myrepo": {"url": "git@x:r.git", "branch": "dev", "e2e_dir": "tests"}})

    repos = load_e2e_repos()

    assert len(repos) == 1
    assert repos[0].name == "myrepo"
    assert repos[0].url == "git@x:r.git"
    assert repos[0].branch == "dev"
    assert repos[0].e2e_dir == "tests"


def test_load_config_boots_from_db_registries(control_store: ControlStore) -> None:
    control_store.set_settings(
        {"overlays": {"db-overlay": {"class": "dbpkg.settings"}}, "e2e_repos": {"myrepo": {"url": "git@x:r.git"}}}
    )

    config = load_config()

    assert config.raw["overlays"] == {"db-overlay": {"class": "dbpkg.settings"}}
    assert config.raw["e2e_repos"] == {"myrepo": {"url": "git@x:r.git"}}


@pytest.mark.usefixtures("control_store")
def test_load_config_with_no_db_registry_is_empty() -> None:
    config = load_config()

    assert "overlays" not in config.raw
    assert "e2e_repos" not in config.raw


class TestAnUnreadableStoreIsNotAnEmptyRegistry:
    """An errored store and an empty one give the same ``raw`` — never the same silence.

    An unreadable store makes every configured overlay vanish, which surfaces downstream as
    "unknown overlay" rather than as the config fault it is. Boot must still proceed, so the
    fault is recorded where ``t3 doctor`` reads it instead of being raised.
    """

    def test_an_unreachable_store_records_the_degraded_read(
        self, control_store: ControlStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        control_store.set_setting("overlays", {"db-overlay": {"class": "dbpkg.settings"}})
        assert load_config().raw["overlays"], "control: a readable store must populate the registry"
        override_read_health.clear_degraded_read()
        monkeypatch.setenv(URL_SETTING, UNREACHABLE_CONTROL_DB_URL)

        config = load_config()

        assert "overlays" not in config.raw
        report = override_read_health.degraded_read_report()
        assert report is not None, "an errored registry read must not resolve to a silent absence"
        assert any("_inject_db_registries" in caller for caller in report.callers)

    def test_an_absent_row_records_nothing(self, control_store: ControlStore) -> None:
        control_store.set_setting("e2e_repos", {"myrepo": {"url": "git@x:r.git"}})
        override_read_health.clear_degraded_read()

        assert "overlays" not in load_config().raw
        assert override_read_health.degraded_read_report() is None


class TestAMomentarilyLockedStoreIsNotAnUnreadableOne:
    """Contention is transient by construction, so giving up on it reports a fault that is not one.

    A cold read waits out a table lock held for a moment, such as a committing writer or a
    schema change; one that gave up at once recorded every such lock as a degraded config
    tier, and the safety clamp then resolved every autonomy/approval gate to its most
    restrictive value against a store that was perfectly readable a moment later.
    """

    def test_a_held_lock_neither_empties_the_registry_nor_records_a_fault(self, control_store: ControlStore) -> None:
        registry = {"db-overlay": {"class": "dbpkg.settings"}}
        control_store.set_setting("overlays", registry)
        override_read_health.clear_degraded_read()

        with table_locked_exclusively(control_store, release_after=_LOCK_HELD_SECONDS):
            config = load_config()

        assert config.raw["overlays"] == registry
        assert override_read_health.degraded_read_report() is None

    def test_a_lock_that_outlasts_the_read_budget_records_the_fault(
        self, control_store: ControlStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The foil: the lock really blocks the read, so the test above proves the wait rather than a fast read.
        monkeypatch.setattr(cold_db, "STATEMENT_TIMEOUT_MS", 100)
        control_store.set_setting("overlays", {"db-overlay": {"class": "dbpkg.settings"}})
        override_read_health.clear_degraded_read()

        with table_locked_exclusively(control_store):
            config = load_config()

        assert "overlays" not in config.raw
        assert override_read_health.degraded_read_report() is not None
