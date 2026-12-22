"""Cold-hook overlay-registry readers resolve the stored row, DB-only.

The ``overlays`` registry lives in the DB-home ``ConfigSetting`` store. Three Django-free cold-hook readers
resolve it DB-only via ``cold_reader``. These tests seed the ``overlays`` row of a real control database and prove
each reader returns the overlay config from it, and that the readers resolve to an empty registry (never a weakened
gate) when no control database is named.

The three readers under test:

* ``managed_repo.load_protected_branches`` — overlay ``protected_branches``;
* ``managed_repo.overlay_managed_repo_signals`` — overlay repo slugs + ``path``;
* ``self_dm_destinations.read_self_dm_destinations`` — overlay Slack DM/user ids.
"""

from pathlib import Path

from hooks.scripts import managed_repo, self_dm_destinations
from tests._control_store import ControlStore


class TestLoadProtectedBranchesDbFirst:
    def test_overlay_development_branch_from_db(self, control_store: ControlStore) -> None:
        control_store.set_setting("overlays", {"t3-acme": {"protected_branches": ["development", "release"]}})

        branches = managed_repo.load_protected_branches()

        assert "development" in branches
        assert "release" in branches
        assert {"main", "master"} <= branches


class TestOverlayManagedRepoSignalsDbFirst:
    def test_overlay_repo_and_path_from_db(self, control_store: ControlStore, tmp_path: Path) -> None:
        overlay_path = tmp_path / "overlay-clone"
        overlay_path.mkdir()
        control_store.set_setting(
            "overlays",
            {
                "t3-acme": {
                    "workspace_repos": ["acme-eng/widget-overlay"],
                    "frontend_repos": ["acme-eng/widget-frontend"],
                    "path": str(overlay_path),
                }
            },
        )

        slugs, paths = managed_repo.overlay_managed_repo_signals()

        assert slugs == ["acme-eng/widget-overlay", "acme-eng/widget-frontend"]
        assert paths == [overlay_path.resolve()]


class TestSelfDmDestinationIdsDbFirst:
    def test_overlay_slack_ids_from_db(self, control_store: ControlStore) -> None:
        control_store.set_setting(
            "overlays",
            {
                "t3-acme": {"slack_user_id": "U0ACMEUSER0", "slack_dm_channel_id": "D0DEMOCHAN1"},
                "t3-widget": {"slack_dm_channel_id": "D0DEMOCHAN2"},
            },
        )

        dest = self_dm_destinations.read_self_dm_destinations()

        assert dest.resolved is True
        assert "U0ACMEUSER0" in dest.ids
        assert "D0DEMOCHAN1" in dest.ids
        assert "D0DEMOCHAN2" in dest.ids

    def test_unresolved_when_no_control_database_is_named(self) -> None:
        dest = self_dm_destinations.read_self_dm_destinations()

        assert dest.resolved is False
        assert dest.ids == frozenset()
