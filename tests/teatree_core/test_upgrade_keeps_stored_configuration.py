# test-path: cross-cutting — an upgrade through every core migration and the boot seed; no single-module mirror.
"""An install at the first migration, upgraded to the head and seeded again, keeps what it stored and gains the rest."""

from io import StringIO

import pytest
from django.core.management import call_command
from django.db import connection
from django.db.migrations.recorder import MigrationRecorder
from django.test import TransactionTestCase

from teatree.core.models import ConfigSetting, Loop
from tests.db_alias import migrated_default_copy, unmigrate_core
from tests.teatree_core._migration_graph import core_head_migration, core_initial_migration, core_migration_names


def _applied_core_migrations() -> set[str]:
    return set(MigrationRecorder(connection).migration_qs.filter(app="core").values_list("name", flat=True))


@pytest.mark.timeout(480)
@pytest.mark.usefixtures("worker_template_built")
class TestAnInstallUpgradedFromTheFirstMigration(TransactionTestCase):
    def setUp(self) -> None:
        self.enterContext(migrated_default_copy())
        call_command("seed_loops", stdout=StringIO())
        unmigrate_core(to=core_initial_migration())

    def _upgrade(self) -> None:
        call_command("migrate", "--no-input", verbosity=0)
        call_command("seed_loops", stdout=StringIO())

    def test_the_rehearsal_starts_behind_the_head_and_ends_on_it(self) -> None:
        assert _applied_core_migrations() == {core_initial_migration()}

        self._upgrade()

        assert _applied_core_migrations() == set(core_migration_names())
        assert core_head_migration() in _applied_core_migrations()

    def test_a_stored_setting_and_a_tuned_loop_survive_the_upgrade(self) -> None:
        ConfigSetting.objects.set_value("provision_max_concurrency", 4)
        Loop.objects.filter(name="inbox").update(delay_seconds=90)

        self._upgrade()

        assert ConfigSetting.objects.get(key="provision_max_concurrency").value == 4
        assert Loop.objects.get(name="inbox").delay_seconds == 90

    def test_a_default_the_install_lacked_is_applied_by_the_upgrade(self) -> None:
        Loop.objects.filter(name="news").delete()

        self._upgrade()

        assert Loop.objects.filter(name="news").exists()

    def test_a_second_upgrade_changes_nothing(self) -> None:
        Loop.objects.filter(name="inbox").update(delay_seconds=90)
        self._upgrade()
        before = sorted(Loop.objects.values_list("name", "delay_seconds", "daily_at", "colleague_facing"))

        self._upgrade()

        assert sorted(Loop.objects.values_list("name", "delay_seconds", "daily_at", "colleague_facing")) == before
