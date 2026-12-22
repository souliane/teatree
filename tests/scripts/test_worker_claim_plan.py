from django.db import connection
from django.test import TestCase
from django_tasks_db.models import DBTaskResult
from django_tasks_db.utils import exclusive_transaction

FINISHED_HISTORY_ROWS = 200_000
READY_ROWS = 50
READY_INDEX = "tasks_db_new_ordering_idx"


class TestWorkerClaimPlan(TestCase):
    def test_a_claim_over_a_large_finished_history_uses_the_ready_index(self) -> None:
        with connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO django_tasks_database_dbtaskresult "
                "(id, status, enqueued_at, args_kwargs, priority, task_path, worker_ids, queue_name, backend_name, "
                "run_after, exception_class_path, traceback) "
                "SELECT md5(n::text)::uuid, CASE WHEN n <= %s THEN 'READY' ELSE 'SUCCESSFUL' END, "
                "'2026-01-01 00:00:00+00', '{}', 0, 'example.task', '[]', 'default', 'default', "
                "'2026-01-01 00:00:00+00', '', '' FROM generate_series(1, %s) AS n",
                [READY_ROWS, FINISHED_HISTORY_ROWS],
            )
            cursor.execute("ANALYZE django_tasks_database_dbtaskresult")
        ready = DBTaskResult.objects.ready().filter(queue_name="default")
        assert READY_INDEX in ready[:1].explain()
        with exclusive_transaction():
            row = ready.get_locked()
            assert row is not None
            row.claim("claim-proof")
        row.refresh_from_db()
        assert row.status == "RUNNING"
        with connection.cursor() as cursor:
            cursor.execute(f"DROP INDEX {READY_INDEX}")
        assert READY_INDEX not in ready[:1].explain()
