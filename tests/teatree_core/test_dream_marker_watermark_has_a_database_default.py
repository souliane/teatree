"""The dream marker's watermark column has a database default, so a worker of the previous image can insert.

During a rolling deploy the predecessor still runs while the schema already carries the column; its insert does not
name the column, so without a database default the row is refused as NOT NULL.
"""

from django.db import connection
from django.test import TestCase

from teatree.core.models import DreamRunMarker


class TestTheWatermarkColumnHasADatabaseDefault(TestCase):
    def test_the_column_carries_a_database_default_of_zero(self) -> None:
        table = DreamRunMarker._meta.db_table
        with connection.cursor() as cursor:
            columns = {column.name: column for column in connection.introspection.get_table_description(cursor, table)}

        assert columns["slack_dm_watermark"].default in {"0", 0}

    def test_an_insert_that_does_not_name_the_column_stores_zero(self) -> None:
        table = DreamRunMarker._meta.db_table
        fields = [
            field
            for field in DreamRunMarker._meta.concrete_fields
            if not field.primary_key and field.name != "slack_dm_watermark"
        ]
        values = [field.get_db_prep_save(field.get_default(), connection) for field in fields]
        quote = connection.ops.quote_name
        with connection.cursor() as cursor:
            cursor.execute(
                f"INSERT INTO {quote(table)} ({', '.join(quote(field.column) for field in fields)}) "  # noqa: S608 — table and column names come from the model's own metadata, values are bound parameters
                f"VALUES ({', '.join(['%s'] * len(fields))})",
                values,
            )

        assert DreamRunMarker.objects.get().slack_dm_watermark == 0
