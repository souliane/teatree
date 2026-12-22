import logging
from collections.abc import Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import partial
from typing import Self

from teatree.core.models import Task, TaskAttempt
from teatree.incidents.route_fallback import RouteSelector, RouteSweep, route_sweep

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _ReadFact[T]:
    value: T | Exception

    @classmethod
    def read(cls, function: Callable[[], T]) -> Self:
        try:
            return cls(function())
        except Exception as error:
            logger.debug("Requeue preflight captured a deferred read failure", exc_info=True)
            return cls(error)

    def get(self) -> T:
        if isinstance(self.value, Exception):
            raise self.value
        return self.value


@dataclass(frozen=True)
class RequeueFacts:
    task_id: int
    route: _ReadFact[RouteSweep | None]


_facts: ContextVar[RequeueFacts | None] = ContextVar("requeue_facts", default=None)


def route_for_task(task: Task, attempt: TaskAttempt | None, select_route: RouteSelector) -> RouteSweep | None:
    if (facts := _facts.get()) is not None and facts.task_id == task.pk:
        return facts.route.get()
    return route_sweep(task, attempt, select_route)


@contextmanager
def requeue_facts(task: Task, attempt: TaskAttempt | None, select_route: RouteSelector) -> Generator[None]:
    facts = RequeueFacts(
        int(task.pk),
        _ReadFact.read(partial(route_for_task, task, attempt, select_route)),
    )
    token = _facts.set(facts)
    try:
        yield
    finally:
        _facts.reset(token)
