"""The django-tasks queues teatree runs on: each queue name, and the one allowlist every setting reads.

``django_tasks_db.DatabaseBackend`` validates ``queue_name`` when the ``@task`` decorator runs, so a queue
missing from a ``TASKS["default"]["QUEUES"]`` allowlist makes the module that declares the task unimportable.
The production settings, the test settings and every test override build that allowlist from
:data:`TASK_QUEUES`, so a new queue is added here once and nowhere else
(pinned by ``tests/conformance/test_task_queues_have_one_home.py``).
"""

from typing import Any

DEFAULT_TASK_QUEUE = "default"
#: The queue every bulk loop timer chain rides, on the worker's shared loop executors.
LOOPS_QUEUE = "loops"
#: The queue of the control loops' timers: the worker runs one executor here per control loop.
RESERVED_LOOPS_QUEUE = "loops_dispatch"
#: Bounded review, answering and maintenance tasks.
CHEAP_TASK_QUEUE = "cheap"
#: The worker keeps one executor on this queue for the admin's messages, outside the shared seat bound.
COORDINATOR_TASK_QUEUE = "coordinator"
#: Staged reviews, owner-card tasks and any jobs already queued under this name.
LOOP_LANE_TASK_QUEUE = "colleague_review"
PERIODIC_TASK_QUEUE = "periodic"
#: One executor of its own, so a teardown never waits behind task work and never delays it.
TEARDOWN_TASK_QUEUE = "teardown"
#: The headless queues each served by executors of their own, outside the shared ``default,cheap`` count.
RESERVED_TASK_QUEUES = (COORDINATOR_TASK_QUEUE, PERIODIC_TASK_QUEUE, LOOP_LANE_TASK_QUEUE, TEARDOWN_TASK_QUEUE)
#: Every queue a headless task runs on: the shared pair, then the reserved ones.
HEADLESS_TASK_QUEUES = (CHEAP_TASK_QUEUE, DEFAULT_TASK_QUEUE, *RESERVED_TASK_QUEUES)

TASK_QUEUES = (LOOPS_QUEUE, RESERVED_LOOPS_QUEUE, *HEADLESS_TASK_QUEUES)

DATABASE_TASKS_BACKEND = "django_tasks_db.DatabaseBackend"


def tasks_setting(*extra_queues: str, backend: str = DATABASE_TASKS_BACKEND) -> dict[str, dict[str, Any]]:
    """The ``TASKS`` setting: *backend* accepting every teatree queue, plus *extra_queues*."""
    return {"default": {"BACKEND": backend, "QUEUES": [*TASK_QUEUES, *extra_queues]}}
