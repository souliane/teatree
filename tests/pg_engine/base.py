"""The control-database engine with Django's PostgreSQL floor lowered to 14, for a local test server older than 15.

Production and CI run PostgreSQL 15 or later, where Django's own floor applies; the floor here only lets a local
14.x server stand in for targeted runs.

A test wraps itself in one transaction, so code that closes old connections (a drained task, a finished request)
must leave a connection with an open transaction alone.
"""

from django.db.backends.postgresql.features import DatabaseFeatures as PostgresFeatures

from teatree.db.postgres.base import DatabaseWrapper as ControlDatabaseWrapper
from tests.pg_engine.creation import DatabaseCreation


class DatabaseFeatures(PostgresFeatures):
    minimum_database_version = (14,)


class DatabaseWrapper(ControlDatabaseWrapper):
    features_class = DatabaseFeatures
    creation_class = DatabaseCreation

    def close(self) -> None:
        if not self.in_atomic_block:
            super().close()

    def close_if_unusable_or_obsolete(self) -> None:
        if not self.in_atomic_block:
            super().close_if_unusable_or_obsolete()
