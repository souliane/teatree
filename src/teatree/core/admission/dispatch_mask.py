"""The loop mask every headless (django-tasks) job reads before it starts work, and the transition jobs' preamble.

It extends ``claim_admission_block_reason`` with the loop that owns the work (:class:`OwningLoop`): ``dispatch`` for a
headless task, ``inbox`` for the coordinator, whose admin messages only that loop routes, and for a ticket-transition
job the loop its work feeds. That arm cannot live in ``managers_task_claim`` itself: ``teatree.loops.enable_verdict``
reaches back to it through ``core.models``, and tach forbids the cycle.
"""

import datetime as dt
import logging
from collections.abc import Callable
from enum import StrEnum
from functools import wraps
from typing import TYPE_CHECKING, Concatenate, TypedDict, overload

from django.db.models import Q
from django.tasks import TaskResultStatus
from django.utils import timezone
from django.utils.module_loading import import_string
from django_tasks_db.models import DBTaskResult

from teatree.core.admission.runtime_hooks import hooks
from teatree.core.managers_task_claim import claim_admission_block_reason
from teatree.core.models import Loop, Task, Ticket
from teatree.loops.enable_verdict import admits_through_a_token_outage, loop_admits

if TYPE_CHECKING:
    from django.tasks import Task as DjangoTask


class TransitionResult(TypedDict, total=False):
    ticket_id: int
    ok: bool
    skipped: bool
    state: str
    detail: str


type TransitionJob[**P] = Callable[Concatenate[int, P], TransitionResult]

logger = logging.getLogger(__name__)

TICKET_GONE = "the ticket no longer exists"


class OwningLoop(StrEnum):
    """The loop whose admission a kind of headless work waits for."""

    DISPATCH = "dispatch"
    COORDINATOR = "inbox"
    SHIP = "ship"

    def admitted(self, *, own_pool: bool = False) -> bool:
        """A coordinator turn is held on tokens by the model guard; a push and own-pool work spend no instance token."""
        if self is OwningLoop.DISPATCH and not own_pool:
            return loop_admits(self)
        return admits_through_a_token_outage(self)


def job_outstanding(
    task_path: str, first_arg: int | str | None, *, running_since: dt.datetime | None = None, ready_only: bool = False
) -> bool:
    outstanding = Q(status=TaskResultStatus.READY)
    if not ready_only:
        running = Q(status=TaskResultStatus.RUNNING)
        if running_since is not None:
            running &= Q(started_at__gte=running_since)
        outstanding |= running
    return DBTaskResult.objects.filter(outstanding, task_path=task_path, args_kwargs__args__0=first_arg).exists()


def loop_mask_reason(loop: OwningLoop, *, own_pool: bool = False) -> str:
    return "" if loop.admitted(own_pool=own_pool) else f"the {loop} loop is masked off by the active mode/hold"


def headless_admission_block_reason(*, owner_message: bool = False, own_pool: bool = False) -> str:
    """Why no headless task may start; the owner's message waits for the coordinator's loop, never for dispatch."""
    owner = OwningLoop.COORDINATOR if owner_message else OwningLoop.DISPATCH
    return claim_admission_block_reason() or loop_mask_reason(owner, own_pool=own_pool)


def task_admission_block_reason(task_pk: int, *, owner_message: bool = False) -> str:
    """Why the task may not start now: the instance's token outage holds no work on a person's own pool.

    The task row is read only once the token-outage mask alone holds it, so a frozen or skewed worker reads none.
    """
    blocked = headless_admission_block_reason(owner_message=owner_message)
    if not blocked or owner_message or headless_admission_block_reason(own_pool=True):
        return blocked
    task = Task.objects.select_related("ticket").get(pk=task_pk)
    return blocked if hooks.instance_credentials_hold(task) else ""


@overload
def ticket_transition[**P]() -> Callable[[TransitionJob[P]], TransitionJob[P]]: ...
@overload
def ticket_transition[**P](loop: OwningLoop, *, state: str) -> Callable[[TransitionJob[P]], TransitionJob[P]]: ...
def ticket_transition[**P](
    loop: OwningLoop | None = None, *, state: str = ""
) -> Callable[[TransitionJob[P]], TransitionJob[P]]:
    """A job for a removed ticket skips; one *loop* holds asks again at its cadence while the ticket is in *state*."""
    if loop is not None and not state:
        msg = f"a transition the {loop} loop holds names the state it waits in, or it never asks again"
        raise TypeError(msg)

    def preamble(body: TransitionJob[P]) -> TransitionJob[P]:
        @wraps(body)
        def run(ticket_id: int, *args: P.args, **kwargs: P.kwargs) -> "TransitionResult":
            ticket = Ticket.objects.filter(pk=ticket_id).first()
            if ticket is None:
                logger.info("%s skipped for ticket %s: %s", body.__name__, ticket_id, TICKET_GONE)
                return {"ticket_id": ticket_id, "skipped": True, "detail": TICKET_GONE}
            if loop is None or not (masked := loop_mask_reason(loop)):
                return body(ticket_id, *args, **kwargs)
            if ticket.state != state:
                return {"ticket_id": ticket_id, "skipped": True, "state": str(ticket.state)}
            job = import_string(f"{body.__module__}.{body.__qualname__}")
            asked = _ask_again(job, loop, ticket_id, *args, **kwargs)
            return {"ticket_id": ticket_id, "skipped": True, "detail": f"{masked}; {asked}"}

        return run

    return preamble


def _ask_again(job: "DjangoTask", loop: OwningLoop, ticket_id: int, *args: object, **kwargs: object) -> str:
    if job_outstanding(job.module_path, ticket_id, running_since=timezone.now()):
        return "it is already queued to ask again"
    if not job.get_backend().supports_defer:
        logger.warning(
            "%s for ticket %s is held and its backend cannot defer it; nothing asks again", job.name, ticket_id
        )
        return "the task backend cannot defer, so nothing asks again"
    row = Loop.objects.filter(name=loop).first()
    wait = dt.timedelta(seconds=(row.cadence_seconds if row else None) or Loop.WAKE_FLOOR_SECONDS)
    job.using(run_after=timezone.now() + wait).enqueue(ticket_id, *args, **kwargs)
    return f"it asks again in {int(wait.total_seconds())}s"


__all__ = [
    "OwningLoop",
    "headless_admission_block_reason",
    "job_outstanding",
    "loop_mask_reason",
    "task_admission_block_reason",
    "ticket_transition",
]
