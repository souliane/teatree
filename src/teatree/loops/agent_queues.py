"""The executor queues the worker runs for headless task work, re-read on every supervisor poll.

One executor per measured seat, one per outstanding periodic or staged job on its own queue, and one for teardown.
"""

import logging
from typing import TYPE_CHECKING

from django.db.models import Count
from django.tasks import TaskResultStatus
from django_tasks_db.models import DBTaskResult

from teatree.task_queues import LOOP_LANE_TASK_QUEUE, PERIODIC_TASK_QUEUE, TEARDOWN_TASK_QUEUE

if TYPE_CHECKING:
    from teatree.core.admission.measured_admission import Decision

logger = logging.getLogger(__name__)
_DEDICATED_QUEUES = (PERIODIC_TASK_QUEUE, LOOP_LANE_TASK_QUEUE)


def agent_executor_queues(capacity: "Decision | None") -> tuple[str, ...]:
    count = min(capacity.bound, max(1, capacity.count)) if capacity is not None else 1
    return ("default,cheap",) * count


def dedicated_executors() -> tuple[str, ...]:
    waiting_or_running = (TaskResultStatus.READY, TaskResultStatus.RUNNING)
    counts = dict(
        DBTaskResult.objects.filter(status__in=waiting_or_running, queue_name__in=_DEDICATED_QUEUES)
        .values("queue_name")
        .annotate(jobs=Count("pk"))
        .values_list("queue_name", "jobs")
    )
    return tuple(queue for queue in _DEDICATED_QUEUES for _ in range(counts.get(queue, 0)))


def read_agent_queues() -> tuple[str, ...]:
    from teatree.core.agent_admission import headless_capacity

    try:
        capacity = headless_capacity()
    except Exception:
        logger.exception("measured admission unreadable; retaining one executor")
        capacity = None
    try:
        dedicated = dedicated_executors()
    except Exception:
        logger.exception("dedicated jobs unreadable; retaining one executor per queue")
        dedicated = _DEDICATED_QUEUES
    return (*agent_executor_queues(capacity), *dedicated, TEARDOWN_TASK_QUEUE)
