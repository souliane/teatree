"""Run two database writes through separate connections and observe real lock contention."""

import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor, wait

from django.db import connection, transaction

from teatree.utils.thread_db import close_thread_db_connections


def competing_write(
    first: Callable[[], bool], second: Callable[[], bool], *, while_blocked: Callable[[], None] | None = None
) -> bool:
    """Let the second writer finish or block on the first before committing the first."""
    backend: Future[int] = Future()

    def contend() -> bool:
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                backend.set_result(cursor.fetchone()[0])
            return second()
        finally:
            close_thread_db_connections()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            assert first()
            rival = pool.submit(contend)
            pid = backend.result(timeout=10)
            deadline = time.monotonic() + 10
            with connection.cursor() as cursor:
                while not rival.done():
                    cursor.execute("SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))", [pid])
                    if cursor.fetchone()[0]:
                        break
                    assert time.monotonic() < deadline, "second writer neither completed nor waited for the first"
                    wait([rival], timeout=0.01)
            if while_blocked is not None:
                while_blocked()
        return rival.result(timeout=10)
