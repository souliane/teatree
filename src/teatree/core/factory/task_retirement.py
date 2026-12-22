"""Retire an open task its ticket no longer needs; an unfinished ticket left with no task gets its next step at once.

A PENDING row is failed as superseded, a CLAIMED row is never touched, and a never-run coding or
debugging row stays while any of its checkouts holds commits the remote has not received, or while one
cannot be read: an unknown state is never a retirement verdict. When the
retirement leaves a work-state author ticket with no open task, the phase its state implies is
minted in the same transaction, unless its work is judged not wanted; a refused mint rolls the retirement back. A live
reviewer ticket records a wait the started-tickets classifier reads as explained; an author ticket in review is already
explained by its pull request.
"""

import datetime as dt
import logging
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from django.db import transaction
from django.utils import timezone

from teatree.core.factory.task_relevance import irrelevance_reason
from teatree.core.factory.ticket_next_step import schedule_for_state
from teatree.core.intake.fix_first import AUTHOR_STATE_PHASE, stuck_idle_hours
from teatree.core.modelkit.phases import normalize_phase
from teatree.core.modelkit.task_failure_taxonomy import SUPERSEDED_PREFIX
from teatree.core.models import Task, Ticket, Worktree
from teatree.core.models.errors import InvalidTransitionError
from teatree.core.models.ticket_wanted_record import wanted_refusal
from teatree.utils import git
from teatree.utils.run import CommandFailedError

NEXT_STEP_STATES = frozenset(
    {
        Ticket.State.WORK_STARTED,
        Ticket.State.PLAN_RECORDED,
        Ticket.State.CODED,
        Ticket.State.TESTED,
    }
)
_KEPT_FOR_PUSH_PHASES = frozenset({"coding", "debugging"})
WAIT_SET_BY = "task-retirement"
#: How many irrelevant candidates one claim walk retires; past it they are only passed over.
CLAIM_RETIRE_LIMIT = 5
_RETIRING: ContextVar[bool] = ContextVar("teatree_task_retiring", default=False)

logger = logging.getLogger(__name__)


class Outcome(StrEnum):
    RETIRED = "retired"
    KEPT_CLAIMED = "kept: claimed by a live run"
    KEPT_UNPUSHED = "kept: its checkout holds unpushed commits"
    KEPT_UNREADABLE = "kept: its checkout could not be read"
    KEPT_REFUSED = "kept: the next step was refused"
    NOT_OPEN = "not open"


@dataclass(frozen=True, slots=True)
class Retirement:
    """What happened (or, for a plan, would happen) to one task, and the ticket's next step."""

    task: Task
    outcome: Outcome
    reason: str
    next_step: str

    @property
    def kept(self) -> bool:
        return self.outcome in {
            Outcome.KEPT_CLAIMED,
            Outcome.KEPT_UNPUSHED,
            Outcome.KEPT_UNREADABLE,
            Outcome.KEPT_REFUSED,
        }


def superseded_reason(cause: str) -> str:
    cleaned = cause.strip()
    return cleaned if cleaned.startswith(SUPERSEDED_PREFIX) else f"{SUPERSEDED_PREFIX}{cleaned}"


def plan_retirement(task: Task, *, cause: str) -> Retirement:
    """What :func:`retire_irrelevant` would do to *task*, read from the database and its checkout, writing nothing."""
    reason = superseded_reason(cause)
    if task.status == Task.Status.CLAIMED:
        return Retirement(task, Outcome.KEPT_CLAIMED, reason, "none")
    if task.status != Task.Status.PENDING:
        return Retirement(task, Outcome.NOT_OPEN, reason, "none")
    if (kept := kept_for_push_outcome(task)) is not None:
        return Retirement(task, kept, reason, "none")
    return Retirement(task, Outcome.RETIRED, reason, _next_step(task, apply=False))


def retire_irrelevant(task: Task, *, cause: str) -> Retirement:
    """Fail a PENDING *task* as superseded by *cause*, and mint its ticket's next step in the same transaction."""
    try:
        with transaction.atomic():
            locked = Task.objects.select_for_update().select_related("ticket").get(pk=task.pk)
            planned = plan_retirement(locked, cause=cause)
            if planned.outcome is not Outcome.RETIRED:
                return planned
            with _retiring():
                locked.fail(reason=planned.reason, by_holder=False)
            return Retirement(locked, Outcome.RETIRED, planned.reason, _next_step(locked, apply=True))
    except InvalidTransitionError as exc:
        task.refresh_from_db()
        return Retirement(task, Outcome.KEPT_REFUSED, superseded_reason(cause), f"refused: {exc}")


def retiring_now() -> bool:
    """Whether the save in progress is a PENDING row being retired, which frees no running slot."""
    return _RETIRING.get()


@contextmanager
def _retiring() -> Iterator[None]:
    token = _RETIRING.set(True)
    try:
        yield
    finally:
        _RETIRING.reset(token)


def retire_if_irrelevant(task: Task, *, at: str) -> bool:
    """Retire *task* when the relevance rule says it is no longer needed, naming *at*; whether it must not run."""
    if (reason := irrelevance_reason(task)) is None:
        return False
    _retire_for(task, reason=reason, at=at)
    return True


def _retire_for(task: Task, *, reason: str, at: str) -> None:
    retirement = retire_irrelevant(task, cause=f"{at}: {reason.removeprefix(SUPERSEDED_PREFIX)}")
    logger.info("Task %s at %s: %s (%s); next step: %s", task.pk, at, retirement.outcome, reason, retirement.next_step)


def first_relevant_pk(candidates: Iterable[Task], *, refusal: Callable[[Task], str | None], at: str) -> int | None:
    """The first candidate still needed that *refusal* admits; an irrelevant one is retired before it books a seat.

    At most :data:`CLAIM_RETIRE_LIMIT` are retired per walk; past it an irrelevant candidate is only passed over.
    """
    retires = 0
    for task in candidates:
        if (reason := irrelevance_reason(task)) is None:
            if refusal(task) is None:
                return task.pk
            continue
        if retires < CLAIM_RETIRE_LIMIT:
            retires += 1
            _retire_for(task, reason=reason, at=at)
        else:
            logger.info("Task %s passed over at %s: %s", task.pk, at, reason)
    return None


def kept_for_push_outcome(task: Task) -> Outcome | None:
    """Why a never-run coding or debugging row stays: unpushed checkout commits, or a checkout that cannot be read."""
    if normalize_phase(task.phase) not in _KEPT_FOR_PUSH_PHASES or task.attempts.exists():
        return None
    unpushed = _checkout_unpushed_commits(task.ticket)
    if unpushed is None:
        return Outcome.KEPT_UNREADABLE
    return Outcome.KEPT_UNPUSHED if unpushed else None


def _checkout_unpushed_commits(ticket: Ticket) -> bool | None:
    """Whether any of the ticket's checkouts holds commits origin has not received; ``None`` when one cannot be read.

    Every checkout on disk is read: confirmed unpushed commits in any of them win, then an unreadable one.
    """
    unreadable = False
    for worktree in Worktree.objects.filter(ticket=ticket).order_by("pk"):
        path = worktree.worktree_path
        if not path or not Path(path).is_dir():
            continue
        unpushed = _worktree_unpushed_commits(path, worktree.branch)
        if unpushed:
            return True
        unreadable = unreadable or unpushed is None
    return None if unreadable else False


def _worktree_unpushed_commits(path: str, branch: str) -> bool | None:
    """Whether the checkout at *path* holds commits origin has not received; ``None`` when it cannot be read.

    A branch origin never received is measured against every origin ref, so its own commits count as unpushed.
    """
    tracking = f"refs/remotes/origin/{branch}"
    try:
        pushed = git.check(repo=path, args=["rev-parse", "--verify", "--quiet", tracking])
        since = [f"{tracking}..HEAD"] if pushed else ["HEAD", "--not", "--remotes=origin"]
        count = git.run_strict(repo=path, args=["rev-list", "--count", *since])
        return int(count) > 0
    except (CommandFailedError, OSError, ValueError):
        return None


def _other_open_task(task: Task) -> Task | None:
    return (
        Task.objects.filter(ticket_id=task.ticket_id, status__in=Task.Status.active())
        .exclude(pk=task.pk)
        .order_by("pk")
        .first()
    )


def _needs_a_wait(ticket: Ticket) -> bool:
    return ticket.role == Ticket.Role.REVIEWER and ticket.state in Ticket.pre_ship_states()


def _next_step(task: Task, *, apply: bool) -> str:
    ticket = task.ticket
    if (other := _other_open_task(task)) is not None:
        return f"none: task {other.pk} ({other.phase}) stays open"
    if ticket.role == Ticket.Role.AUTHOR and ticket.state in NEXT_STEP_STATES:
        if (refusal := wanted_refusal(ticket, phase=AUTHOR_STATE_PHASE[ticket.state])) is not None:
            return f"none: {refusal}"
        if not apply:
            return f"a new {AUTHOR_STATE_PHASE[ticket.state]} task"
        minted = schedule_for_state(ticket)
        return f"task {minted.pk} ({minted.phase})"
    if _needs_a_wait(ticket):
        return f"recorded wait until {_record_wait(ticket, task):%Y-%m-%d %H:%M} UTC" if apply else "a recorded wait"
    return f"none: the ticket is {ticket.state}"


def _record_wait(ticket: Ticket, task: Task) -> dt.datetime:
    until = timezone.now() + dt.timedelta(hours=stuck_idle_hours())
    ticket.record_wait(
        f"task {task.pk} ({task.phase}) was retired as no longer needed; no new task is owed",
        until=until,
        set_by=WAIT_SET_BY,
    )
    return until
