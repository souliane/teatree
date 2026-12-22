"""A writer that records a phase without attaching a task takes its session through ``Ticket.ensure_session``.

``resolve_phase_session`` leaves the session it mints open, and an open session reads as live work on the ticket;
``ensure_session`` ends it while no task on it is active. A writer that attaches a task keeps the open session, since
the task is the work.
"""

from tests.conformance._src_tree import calling_sites

HOME = "teatree/core/models/ticket_phase_sessions.py"
TASK_ATTACHING_WRITERS = frozenset({"teatree/core/models/task_enqueue.py", "teatree/core/task_parts/split.py"})


def test_only_the_home_and_the_task_attaching_writers_resolve_the_phase_session() -> None:
    assert set(calling_sites("resolve_phase_session")) == {HOME, *TASK_ATTACHING_WRITERS}
