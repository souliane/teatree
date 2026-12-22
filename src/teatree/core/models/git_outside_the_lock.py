from collections.abc import Callable, Generator
from contextlib import contextmanager
from copy import copy
from typing import TYPE_CHECKING

from django.db import transaction

from teatree.core.modelkit.gate_registry import get_resolver
from teatree.core.modelkit.phases import normalize_phase
from teatree.core.modelkit.task_failure_taxonomy import GIT_READS_UNSETTLED_PREFIX
from teatree.core.models.checkout_exit import checkout_exit_pending, prepared_checkout_exit
from teatree.core.models.task_claim import _refuse_lost_lease, atomic_after_checkout_exit
from teatree.core.models.ticket_worktree_checks import WorktreeProbeUnverifiableError
from teatree.utils.git_replay import GitReplay, fresh_git_reads, read_ahead, rolled_back_unless_answered

if TYPE_CHECKING:
    from teatree.core.models.task import Task

GIT_REPLAY_ROUNDS = 40


class GitReadsUnsettledError(RuntimeError):
    """A Git fact required to settle the save is unreadable or has exceeded the read-ahead budget."""


@contextmanager
def prepare_coding_exit(task: "Task") -> Generator[None]:
    """Bind the candidate before checkout exit, but read its contents only after the holder finishes writing."""
    if normalize_phase(task.phase) != "coding" or not checkout_exit_pending(task):
        yield
        return

    _refuse_lost_lease(task)

    def identity() -> object:
        return get_resolver("checkout_exit_identity")(type(task.ticket).objects.get(pk=task.ticket_id))

    def verify_exit() -> None:
        if identity() != before:
            msg = f"Ticket {task.ticket_id}: checkout ownership changed at exit"
            raise WorktreeProbeUnverifiableError(msg)

    with fresh_git_reads():
        before = identity()
        prepared_checkout_exit(task)
        with read_ahead(verify_exit):
            yield


def settle_reading_git_first[R](task: "Task", save: Callable[[], R]) -> R:
    """Run *save* in :func:`atomic_after_checkout_exit`, each git command it asks for read before the lock is taken."""
    try:
        with prepare_coding_exit(task), task.ticket.read_git_before_completing(task.phase, strict=True):
            return _settle_in_rounds(task, save)
    except WorktreeProbeUnverifiableError as exc:
        raise GitReadsUnsettledError(exc.settlement_reason) from exc


def _settle_in_rounds[R](task: "Task", save: Callable[[], R]) -> R:
    replay = GitReplay()
    claim = copy(task)
    for _ in range(GIT_REPLAY_ROUNDS):
        try:
            with atomic_after_checkout_exit(task), rolled_back_unless_answered(replay):
                settled = save()
        except Exception:
            if not replay.missed:
                vars(task).update(vars(claim))  # as the rollback left the row, so its failure is recorded under it
                raise
        else:
            if not replay.missed:
                return settled
        with transaction.atomic():
            _refuse_lost_lease(claim)
            task.refresh_from_db()
        replay.read_pending()
    msg = (
        f"{GIT_READS_UNSETTLED_PREFIX}task {task.pk} asked for more than {GIT_REPLAY_ROUNDS} git commands while "
        "settling; none ran inside a transaction"
    )
    raise GitReadsUnsettledError(msg)
