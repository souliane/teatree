"""An existing DB carried across a migration squash: which ``django_migrations`` rows it may keep.

Core and ops each start from ONE migration under a NEW name, never a name an earlier chain used, and it replaces
nothing: an install that ran an earlier chain finds it unapplied. A squash's live window therefore rewrites that
install's rows in one transaction: every retired row is deleted and the start is recorded as applied (fake-applied:
the schema is already there).

Each half is load-bearing, and these tests pin both.

A leftover retired row is not harmless: :mod:`teatree.core.process_freshness` reads the NEWEST core row by id against
the loaded ``max_migration.txt``, so a leftover ``0128_*`` row reads as a schema newer than the loaded start: BEHIND,
every claim refused.

The start's own row is what stops a migrate from re-creating every table. Without it, ``migrate`` re-runs its
``CreateModel`` operations against tables that exist and bricks.

The new name is the rollback guard: earlier code meeting a cleaned DB finds none of its own rows (its first migration
included), so its first migrate step fails on the first existing table, inside that migration's transaction, instead
of layering its later migrations over the new schema. A start's name must therefore never be a retired name.
"""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from django.core.management import call_command
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.recorder import MigrationRecorder
from django.db.utils import ProgrammingError
from django.test import TransactionTestCase

from teatree.core.process_freshness import FreshnessVerdict, LoadedSnapshot, _compare
from tests.db_alias import migrated_default_copy
from tests.teatree_core._migration_graph import core_head_migration, core_initial_migration, core_migration_names

#: The names the chains before the starts applied at the last SQLite state.
_RETIRED = json.loads((Path(__file__).parents[1] / "fixtures/retired_migration_names.json").read_text())
PRE_SQUASH_NAMES = {app: frozenset(names.split()) for app, names in _RETIRED.items()}
#: The names the chains before the starts used after the last SQLite state, which that list does not hold.
_RETIRED_AFTER_THE_LAST_SQLITE_STATE = {
    "core": ("0127_widen_the_question_dedupe_marker", "0128_carry_receipt"),
    "ops": ("0004_drop_the_summary_width_checks",),
}
#: Every retired name per app: never on disk again, and never a start's name.
_PRE_SQUASH_ROWS = {
    app: tuple(sorted(PRE_SQUASH_NAMES[app] | set(_RETIRED_AFTER_THE_LAST_SQLITE_STATE[app])))
    for app in ("core", "ops")
}
_PRE_SQUASH_LEAF = "0128_carry_receipt"


def test_each_app_starts_from_one_initial_migration_under_a_new_name() -> None:
    disk = MigrationLoader(None).disk_migrations  # disk only, no DB
    for app, retired in _PRE_SQUASH_ROWS.items():
        names = sorted(name for label, name in disk if label == app)
        assert [name for name in names if disk[app, name].initial] == names[:1], app
        assert not [name for name in names if disk[app, name].replaces], app
        assert not set(names) & set(retired), app
    assert disk["core", core_initial_migration()].initial


def test_migration_guide_prescribes_a_new_name_and_no_automatic_rollback_for_the_next_squash() -> None:
    guide = (Path(__file__).resolve().parents[2] / "docs/blueprint/agent-guide-data.md").read_text(encoding="utf-8")
    _, found, rest = guide.partition("\n### Squashing the migrations")
    assert found, "the migration guide has no 'Squashing the migrations' section"
    section = " ".join(rest.split("\n## ", 1)[0].split("\n### ", 1)[0].split())
    for clause in ("NEW name", "`0001_initial`", "no automatic rollback", "pre-squash backup", "`_PRE_SQUASH_ROWS`"):
        assert clause in section, f"the squash section no longer says {clause!r}"


# Each class below rewrites the ledger, so ``default`` is aimed at a private copy, never the worker's own database.
@pytest.mark.timeout(480)
@pytest.mark.usefixtures("worker_template_built")
class TestLeftoverRetiredRows(TransactionTestCase):
    def setUp(self) -> None:
        self.enterContext(migrated_default_copy())
        self.recorder = MigrationRecorder(connection)

    def _drop_leftovers(self) -> None:
        self.recorder.migration_qs.filter(app="core").exclude(name__in=core_migration_names()).delete()

    def _freshness(self) -> FreshnessVerdict:
        snapshot = LoadedSnapshot(heads={"core": core_head_migration()}, started_at=datetime.now(UTC))
        return _compare(snapshot, connection.alias).verdict

    def test_fileless_retired_rows_plan_nothing(self) -> None:
        for name in _PRE_SQUASH_ROWS["core"]:
            self.recorder.record_applied("core", name)
        executor = MigrationExecutor(connection)
        assert executor.migration_plan(executor.loader.graph.leaf_nodes()) == []

    def test_a_leftover_retired_row_reads_behind(self) -> None:
        self.recorder.record_applied("core", _PRE_SQUASH_LEAF)
        assert self._freshness() is FreshnessVerdict.BEHIND

    def test_once_the_leftovers_are_deleted_it_reads_current(self) -> None:
        self.recorder.record_applied("core", _PRE_SQUASH_LEAF)
        self._drop_leftovers()
        assert self._freshness() is FreshnessVerdict.CURRENT


@pytest.mark.timeout(480)
@pytest.mark.usefixtures("worker_template_built")
class TestTheStartRowIsLoadBearing(TransactionTestCase):
    def setUp(self) -> None:
        self.enterContext(migrated_default_copy())

    def test_without_the_start_row_migrate_bricks_on_the_existing_tables(self) -> None:
        recorder = MigrationRecorder(connection)
        # ops' start depends on core's: with only core's rows gone, migrate stops at the history check instead.
        recorder.migration_qs.filter(app__in=("core", "ops")).delete()
        with pytest.raises(ProgrammingError, match="already exists"):
            call_command("migrate", "core", "--no-input", verbosity=0)
