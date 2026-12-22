"""Per-thread Django DB connection hygiene for teatree's worker threads.

Every thread that touches the ORM gets its OWN thread-local Django connection
(``django.db.connections`` is backed by a thread-critical ``asgiref.local.Local``).
A worker thread that opens one and exits without closing it strands the server session
until CPython finalizes the raw connection at an arbitrary later GC, and a test run under
``filterwarnings = error`` attributes any warning that raises to whatever unrelated test
was running when the GC fired.
"""

import threading


def in_write_window() -> bool:
    """Whether this thread holds a transaction, apart from the one wrapping a Django TestCase."""
    from django.db import connections

    return any(
        not vars(block).get("_from_testcase", False)
        for connection in connections.all(initialized_only=True)
        if connection.connection is not None
        for block in vars(connection)["atomic_blocks"]
    )


def close_thread_db_connections() -> None:
    """Close the calling thread's Django DB connections, raw handle included.

    Call this in a ``finally`` on any worker thread (or pool job) that may have
    touched the ORM, so the thread never strands a DB handle for the garbage
    collector to finalize later. It is a no-op for a thread that never opened a
    connection, and safe to call repeatedly — Django transparently reopens on the
    next query because the wrapper is left dereferenced rather than half-closed.

    Refuses to run on the main thread: it owns the connection a Django ``TestCase`` wraps
    its transaction in. Only a discardable worker thread's connections are this function's business.
    """
    if threading.current_thread() is threading.main_thread():
        return

    from django.db import connections

    for conn in connections.all(initialized_only=True):
        raw = conn.connection
        if raw is None:
            continue
        try:
            raw.close()
        finally:
            # Dereference even if close() raised, so Django reopens cleanly rather
            # than reusing a handle in an unknown state.
            conn.connection = None
