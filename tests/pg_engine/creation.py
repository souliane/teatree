"""A kept worker test database is used again only while its ledger and tables are what the code migrates to.

``--reuse-db`` keeps each worker's database between sessions. One left behind with its ledger rewritten, a second
ledger beside it or a table dropped (a test stopped mid-way) would fail every later session the same way, so it is
dropped and created again. So is one recording a migration the code no longer declares (folded into an earlier one):
the process freshness gate reads it as a newer schema and holds every claim.
"""

from typing import override

from django.apps import apps
from django.db import connections
from django.db.backends.postgresql.creation import DatabaseCreation as PostgresCreation
from django.db.migrations.exceptions import InconsistentMigrationHistory
from django.db.migrations.executor import MigrationExecutor

from tests.db_alias import register_alias, unregister_alias
from tests.pg_engine.ledger import read_ledger

KEPT_ALIAS = "kept_test_database"


class DatabaseCreation(PostgresCreation):
    @override
    def create_test_db(
        self, verbosity: int = 1, autoclobber: bool = False, serialize: bool | None = None, keepdb: bool = False
    ) -> str:
        if keepdb and self.kept_database_differs_from_the_code():
            self._destroy_test_db(self._get_test_db_name(), verbosity)
        return super().create_test_db(verbosity, autoclobber, serialize, keepdb)

    def kept_database_differs_from_the_code(self) -> bool:
        name = self._get_test_db_name()
        with self._nodb_cursor() as cursor:
            cursor.execute("SELECT 1 FROM pg_database WHERE datname = %s", [name])
            if cursor.fetchone() is None:
                return False
        register_alias(KEPT_ALIAS, name)
        kept = connections[KEPT_ALIAS]
        try:
            executor = MigrationExecutor(kept)
            loader = executor.loader
            try:
                loader.check_consistent_history(kept)
            except InconsistentMigrationHistory:
                return True
            modeled = {
                model._meta.db_table for model in apps.get_models() if model._meta.managed and not model._meta.proxy
            }
            declared = set(loader.disk_migrations).union(*(each.replaces for each in loader.disk_migrations.values()))
            return (
                any(row not in declared and row[0] in loader.migrated_apps for row in loader.applied_migrations)
                or bool(executor.migration_plan(loader.graph.leaf_nodes()))
                or not modeled <= set(kept.introspection.table_names())
                or read_ledger(kept.get_connection_params()).has_a_second_ledger
            )
        finally:
            unregister_alias(KEPT_ALIAS)
