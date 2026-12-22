"""The error that repeated and the dispatcher's reading of another route for this work."""

from collections.abc import Sequence
from typing import TYPE_CHECKING, cast

from teatree.agents.data_fence import fenced, shown_line, unfenced
from teatree.core.modelkit.gate_registry import STALL_ROUTE, get_resolver
from teatree.core.repair_loop import STALL_ERROR_EXCERPT, RecoveryRoute, StallFacts

if TYPE_CHECKING:
    from teatree.core.models.task import Task
    from teatree.core.models.task_attempt import TaskAttempt
    from teatree.core.models.ticket import Ticket

_ROUTE_RECORD = "recovery route"


def recovery_route(
    ticket: "Ticket", phase: str, task: "Task | None", attempts: Sequence["TaskAttempt"] = ()
) -> RecoveryRoute:
    return cast("RecoveryRoute", get_resolver(STALL_ROUTE)(ticket, phase, task, attempts))


def stall_facts(attempts: Sequence["TaskAttempt"]) -> StallFacts:
    newest = attempts[-1]
    task = newest.task
    return StallFacts(newest.error, recovery_route(task.ticket, task.phase, task, attempts))


def route_record(stall: StallFacts | None) -> str:
    """The stall's route as a halted task records it: one plain line, secrets masked."""
    return fenced(_ROUTE_RECORD, shown_line(stall.route.sentence, STALL_ERROR_EXCERPT)) if stall else ""


def recorded_route(execution_reason: str) -> str:
    return next(iter(unfenced(_ROUTE_RECORD, execution_reason)), "")
