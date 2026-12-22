"""A write the database itself refuses, as a failing constraint would, for the length of a block."""

from collections.abc import Iterator
from contextlib import contextmanager

from django.db import DEFAULT_DB_ALIAS, connections
from psycopg2 import sql

_FUNCTION = """
CREATE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION USING MESSAGE = {message}, ERRCODE = 'integrity_constraint_violation';
END
$$
"""
_TRIGGER = "CREATE TRIGGER {name} BEFORE {event} ON {table} FOR EACH ROW {when} EXECUTE FUNCTION {name}()"


@contextmanager
def refused_write(
    table: str, event: str, *, when: str = "", message: str = "test write refused", using: str = DEFAULT_DB_ALIAS
) -> Iterator[None]:
    """Refuse *event* (``INSERT``, ``UPDATE OF extra``) on *table*, for rows the SQL condition *when* matches.

    The refusal reaches the caller as Django's ``IntegrityError`` carrying *message*.
    """
    name = sql.Identifier(f"refuse_{table}")
    connection = connections[using]
    with connection.cursor() as cursor:
        cursor.execute(sql.SQL(_FUNCTION).format(name=name, message=sql.Literal(message)).as_string(cursor.cursor))
        cursor.execute(
            sql.SQL(_TRIGGER)
            .format(
                name=name,
                event=sql.SQL(event),
                table=sql.Identifier(table),
                when=sql.SQL(f"WHEN ({when})" if when else ""),
            )
            .as_string(cursor.cursor)
        )
    try:
        yield
    finally:
        with connection.cursor() as cursor:
            cursor.execute(
                sql.SQL("DROP TRIGGER {} ON {}").format(name, sql.Identifier(table)).as_string(cursor.cursor)
            )
            cursor.execute(sql.SQL("DROP FUNCTION {}()").format(name).as_string(cursor.cursor))
