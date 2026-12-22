from django.db import connection


def allow_legacy_active_duplicates() -> None:
    # The test transaction restores the index, including when a test fails.
    with connection.cursor() as cursor:
        cursor.execute("DROP INDEX task_active_phase_unique")
