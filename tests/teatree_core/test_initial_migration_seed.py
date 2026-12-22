"""The seed rows core's start migration carries, pinned against the shipped seed.

Core's history is ONE start migration (named on disk; read through ``core_initial_migration()`` so no test pins the
name). Its last operation is a ``RunPython`` that seeds the rows a new database begins with: the default loops, the
``arch_review`` prompt and the ``off`` preset. They are LITERALS (a migration is frozen history and seeds nothing from
live code). :class:`TestSeedLiteralsMatchTheShippedSeed` pins them against the install seed's values, or the values
it declares it replaces, and :class:`TestFreshMigrateSeedsDefaultLoops` proves a migrate from ``zero`` lands them,
on a private database so the worker's own is never unapplied.
"""

import importlib
from collections.abc import Iterator
from dataclasses import dataclass

import pytest
from django.apps import apps as django_apps
from django.core.management import call_command
from django.db import connections
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.state import StateApps
from django.test import override_settings
from pytest_django import DjangoDbBlocker

from teatree.core.models import Loop, Mode, Prompt
from teatree.loops.seed import ARCH_REVIEW_PROMPT_BODY, DEFAULT_LOOPS, script_entry_point_for
from tests.db_alias import RouteAllToAlias, private_databases, unmigrate_core
from tests.teatree_core._migration_graph import core_initial_migration

_migration = importlib.import_module(f"teatree.core.migrations.{core_initial_migration()}")
_removal = importlib.import_module("teatree.core.migrations.0015_remove_devops_thread_loop")
_REMOVED_SINCE = frozenset({_removal.LOOP})
_addition = importlib.import_module("teatree.core.migrations.0030_add_smoke_short_loop")
_ADDED_SINCE = frozenset({_addition.LOOP})
_STARTED_WITH = [spec for spec in DEFAULT_LOOPS if spec.name not in _ADDED_SINCE]
_LOOP_ROWS = {row["name"]: row for row in _migration._LOOP_ROWS}
_COLLEAGUE_FACING = frozenset(spec.name for spec in DEFAULT_LOOPS if spec.colleague_facing)


class TestSeedLiteralsMatchTheShippedSeed:
    """The migration's literals must not drift from ``teatree.loops.seed``."""

    def test_the_loop_rows_are_the_default_loops_in_order_and_the_loops_removed_since(self) -> None:
        names = [row["name"] for row in _migration._LOOP_ROWS]
        assert [name for name in names if name not in _REMOVED_SINCE] == [spec.name for spec in _STARTED_WITH]
        assert set(names) >= _REMOVED_SINCE
        assert not _ADDED_SINCE & set(names)

    def test_each_loop_row_carries_its_shipped_spec(self) -> None:
        rows = {**_LOOP_ROWS, _addition.LOOP: {"name": _addition.LOOP, **_addition.ROW}}
        for spec in DEFAULT_LOOPS:
            row = rows[spec.name]
            assert (row["delay_seconds"], row["daily_at"], row["description"], row["colleague_facing"]) == (
                spec.replaces_delay_seconds or spec.delay_seconds,
                spec.daily_at,
                spec.replaces_description or spec.description,
                spec.colleague_facing,
            ), spec.name
            if spec.is_prompt_backed:
                assert (row["script"], row["prompt"]) == ("", spec.name)
            else:
                assert (row["script"], row["prompt"]) == (script_entry_point_for(spec.name), None)

    def test_no_loop_row_carries_a_manual_override(self) -> None:
        # ``Loop.enabled`` is the MANUAL override; whether a loop runs is the preset's answer.
        assert {row["enabled"] for row in _migration._LOOP_ROWS} == {None}

    def test_the_prompt_row_is_the_arch_review_body(self) -> None:
        (prompt,) = _migration._PROMPT_ROWS
        assert prompt["name"] == "arch_review"
        assert prompt["body"] == ARCH_REVIEW_PROMPT_BODY
        assert prompt["description"] == _LOOP_ROWS["arch_review"]["description"]

    def test_the_off_preset_switches_every_default_loop_off_and_allows_no_action(self) -> None:
        (off,) = _migration._MODE_ROWS
        assert off["name"] == "off"
        assert off["entries"] == dict.fromkeys(sorted({spec.name for spec in _STARTED_WITH} | _REMOVED_SINCE), False)
        assert off["allowed_actions"] == []

    def test_no_row_names_its_own_id(self) -> None:
        # Each row takes the next id, so the database's sequence stays ahead of every seeded row.
        rows = (*_migration._PROMPT_ROWS, *_migration._MODE_ROWS, *_migration._LOOP_ROWS)
        assert not [row["name"] for row in rows if "id" in row]


@dataclass(frozen=True)
class MigratedFromZero:
    alias: str
    tables_at_zero: frozenset[str]


@pytest.fixture(scope="class")
def migrated_from_zero(django_db_setup: None, django_db_blocker: DjangoDbBlocker) -> Iterator[MigratedFromZero]:
    """A private copy of the worker's database, ``core`` unapplied to ``zero`` and migrated again, once per class."""
    with django_db_blocker.unblock(), private_databases() as new_alias:
        alias = new_alias()
        with override_settings(DATABASE_ROUTERS=[RouteAllToAlias(alias)]):
            unmigrate_core(alias)
            at_zero = frozenset(connections[alias].introspection.table_names())
            call_command("migrate", "--no-input", database=alias, verbosity=0)
        yield MigratedFromZero(alias, at_zero)


def _historical_apps(alias: str) -> StateApps:
    """The models a migration runs against, whose managers hide no stored row."""
    executor = MigrationExecutor(connections[alias])
    return executor.loader.project_state(executor.loader.graph.leaf_nodes("core")).apps


def _rows(alias: str) -> tuple[int, int, int]:
    return (Loop.objects.using(alias).count(), Prompt.objects.using(alias).count(), Mode.objects.using(alias).count())


# One unapply of ``core`` and one migrate render the whole start's states; scoped bump over the global 60s detector.
@pytest.mark.timeout(480)
@pytest.mark.django_db(databases="__all__")
class TestFreshMigrateSeedsDefaultLoops:
    """A migrate from ``zero`` runs the seed ``RunPython`` and lands the rows."""

    def test_unapplying_core_drops_every_core_and_ops_table(self, migrated_from_zero: MigratedFromZero) -> None:
        modeled = {
            model._meta.db_table
            for label in ("core", "ops")
            for model in django_apps.get_app_config(label).get_models()
            if model._meta.managed
        }
        assert modeled
        assert not modeled & migrated_from_zero.tables_at_zero

    def test_seeds_every_default_loop_once(self, migrated_from_zero: MigratedFromZero) -> None:
        names = Loop.objects.using(migrated_from_zero.alias).values_list("name", flat=True)
        assert sorted(names) == sorted(spec.name for spec in DEFAULT_LOOPS)

    def test_a_migrated_box_carries_no_manual_override_on_any_loop(self, migrated_from_zero: MigratedFromZero) -> None:
        assert not Loop.objects.using(migrated_from_zero.alias).exclude(enabled=None).exists()

    def test_seeds_colleague_facing_on_exactly_the_colleague_loops(self, migrated_from_zero: MigratedFromZero) -> None:
        facing = Loop.objects.using(migrated_from_zero.alias).filter(colleague_facing=True)
        assert set(facing.values_list("name", flat=True)) == _COLLEAGUE_FACING

    def test_seeds_each_loop_description_from_the_historical_seed(self, migrated_from_zero: MigratedFromZero) -> None:
        by_name = dict(Loop.objects.using(migrated_from_zero.alias).values_list("name", "description"))
        assert by_name == {spec.name: spec.replaces_description or spec.description for spec in DEFAULT_LOOPS}
        assert all(by_name.values())

    def test_slack_answer_is_not_seeded(self, migrated_from_zero: MigratedFromZero) -> None:
        assert not Loop.objects.using(migrated_from_zero.alias).filter(name="slack_answer").exists()

    def test_each_script_loop_points_at_its_own_module(self, migrated_from_zero: MigratedFromZero) -> None:
        for spec in DEFAULT_LOOPS:
            if spec.is_prompt_backed:
                continue
            row = Loop.objects.using(migrated_from_zero.alias).get(name=spec.name)
            assert row.script == script_entry_point_for(spec.name)
            assert row.prompt_id is None

    def test_arch_review_is_prompt_backed_with_the_review_skill_body(
        self, migrated_from_zero: MigratedFromZero
    ) -> None:
        loops = Loop.objects.using(migrated_from_zero.alias).select_related("prompt")
        arch = loops.get(name="arch_review")
        assert arch.script == ""
        assert arch.prompt.body == ARCH_REVIEW_PROMPT_BODY
        assert arch.prompt.description == arch.description

    def test_the_off_preset_is_seeded(self, migrated_from_zero: MigratedFromZero) -> None:
        assert list(Mode.objects.using(migrated_from_zero.alias).values_list("name", flat=True)) == ["off"]

    def test_running_the_seed_and_the_removal_again_changes_nothing(self, migrated_from_zero: MigratedFromZero) -> None:
        alias = migrated_from_zero.alias
        before = _rows(alias)
        historical, editor = _historical_apps(alias), connections[alias].schema_editor()
        _migration._seed_defaults(historical, editor)
        _removal.forwards(historical, editor)
        _addition.forwards(historical, editor)
        assert _rows(alias) == before
