"""The probe rows where the database and the running code must agree: the schema, and the names rows store."""

from unittest.mock import patch

from django.db import OperationalError, connection
from django.db.migrations.recorder import MigrationRecorder
from django.test import TestCase
from django_tasks_db.models import DBTaskResult

from teatree.box_probe.box_probe_rows import State
from teatree.box_probe.box_probe_schema import SCHEMA_CHECK, STORED_NAMES_CHECK, schema_row, stored_names_row
from teatree.config.known_settings import RETIRED_CONFIG_SETTINGS
from teatree.core.models import ConfigSetting, Loop, LoopState
from teatree.core.process_freshness import invalidate_process_freshness
from teatree.core.schema_readiness import invalidate_schema_readiness

GONE_LOOP = "retired_loop_for_the_names_test"


class TestSchemaRow(TestCase):
    def setUp(self) -> None:
        invalidate_schema_readiness()
        invalidate_process_freshness()
        self.addCleanup(invalidate_schema_readiness)
        self.addCleanup(invalidate_process_freshness)

    def test_a_database_and_code_that_agree_are_ok(self) -> None:
        row = schema_row()

        assert (row.check, row.state) == (SCHEMA_CHECK, State.OK)

    def test_a_database_behind_the_code_is_red_and_names_the_migration(self) -> None:
        with patch("teatree.core.schema_readiness.pending_migrations", return_value=["ops.0099_ahead"]):
            row = schema_row()

        assert row.state is State.RED
        assert row.detail.startswith("the worker claims no task: ")
        assert "ops.0099_ahead" in row.detail

    def test_code_behind_a_database_a_newer_image_migrated_is_red_and_names_the_applied_head(self) -> None:
        MigrationRecorder(connection).record_applied("ops", "9999_applied_by_a_newer_image")

        row = schema_row()

        assert row.state is State.RED
        assert row.detail.startswith("the worker claims no task: ")
        assert "9999_applied_by_a_newer_image" in row.detail


class TestTheStoredNamesRow(TestCase):
    databases = "__all__"

    def test_a_box_whose_stored_names_are_all_known_is_ok(self) -> None:
        ConfigSetting.objects.filter(key__in=RETIRED_CONFIG_SETTINGS).delete()

        row = stored_names_row()

        assert (row.check, row.state) == (STORED_NAMES_CHECK, State.OK), row.detail

    def test_an_unknown_name_warns_with_its_kind_and_count(self) -> None:
        Loop.objects.create(name=GONE_LOOP, script="run", delay_seconds=60)
        LoopState.objects.create(name=GONE_LOOP)

        row = stored_names_row()

        assert row.state is State.WARN
        assert f"loop {GONE_LOOP} (2 rows)" in row.detail

    def test_a_retired_setting_a_box_still_stores_warns_naming_it(self) -> None:
        ConfigSetting.objects.set_value("agent_max_turns", 12)

        row = stored_names_row()

        assert row.state is State.WARN
        assert "setting agent_max_turns (1 rows)" in row.detail

    def test_a_kind_that_cannot_be_read_warns_naming_it(self) -> None:
        with patch.object(DBTaskResult.objects, "exclude", side_effect=OperationalError("no such table")):
            row = stored_names_row()

        assert row.state is State.WARN
        assert "could not read task (OperationalError: no such table)" in row.detail
