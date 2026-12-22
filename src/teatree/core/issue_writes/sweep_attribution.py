import logging

from teatree.config.repos_row import RemoteRepository, RepoAction
from teatree.core.modelkit.phases import BACKLOG_SWEEP_PHASE
from teatree.core.models.task import Task
from teatree.core.models.ticket_sweep_run import SOURCE_LOOP, TicketSweepRun
from teatree.core.send_proxy import OutboundBlockedError, normalized_forge_repo

logger = logging.getLogger(__name__)


class SweepScopeRefusedError(OutboundBlockedError):
    """A loop sweep's write fell outside its scope or its own run: nothing was written."""


def as_backlog_sweep(task: Task | None) -> Task | None:
    return task if task is not None and task.phase == BACKLOG_SWEEP_PHASE else None


def loop_sweep_acting() -> bool:
    return as_backlog_sweep(Task.objects.task_of_this_run()) is not None


def refuse_outside_loop_sweep_scope(target: str) -> None:
    """A loop sweep writes only in the factory's own repositories; the owner's own sweep is not held to them."""
    _refuse_loop_sweep_write(target, "", carries_run=False)


def refuse_unattributed_sweep_write(target: str, sweep_run_id: str) -> None:
    """The scope check for a write that takes a run id: a ``backlog_sweep`` task must pass its own."""
    _refuse_loop_sweep_write(target, sweep_run_id, carries_run=True)


def _refuse_loop_sweep_write(target: str, sweep_run_id: str, *, carries_run: bool) -> None:
    task = Task.objects.task_of_this_run()
    if refusal := Task.objects.unresolved_run_task(task):
        msg = f"refusing {target}: {refusal}"
        raise SweepScopeRefusedError(msg)
    sweeping = as_backlog_sweep(task)
    if sweeping is None and not _names_a_loop_run(sweep_run_id):
        return
    address = RemoteRepository.from_item_url(target)
    forge = address.forge if address is not None else "gitlab"
    if refusal := RepoAction.SWEEP_ISSUES.refusal(_forge_repo(target), forge=forge):
        msg = f"refusing {target}: a loop sweep writes only in repositories with sweep_issues. {refusal}"
        raise SweepScopeRefusedError(msg)
    if sweeping is not None and ((carries_run and not sweep_run_id) or not _own_open_run(sweeping, sweep_run_id)):
        msg = (
            f"refusing {target}: a backlog sweep writes only under the open run its task began with "
            "`ticket sweep-begin`, passed as `--sweep-run-id`"
        )
        raise SweepScopeRefusedError(msg)


def _names_a_loop_run(sweep_run_id: str) -> bool:
    return bool(sweep_run_id) and TicketSweepRun.objects.filter(run_id=sweep_run_id, source=SOURCE_LOOP).exists()


def _own_open_run(task: Task, sweep_run_id: str) -> bool:
    runs = TicketSweepRun.objects.filter(task=task, source=SOURCE_LOOP, finished_at=None)
    return (runs.filter(run_id=sweep_run_id) if sweep_run_id else runs).exists()


def _forge_repo(target: str) -> str:
    try:
        return normalized_forge_repo(target)
    except OutboundBlockedError:
        return ""


def record_sweep_change(sweep_run_id: str, issue_url: str) -> None:
    """Attribute a landed mutation to its sweep run, if one is active.

    Best-effort by design: the forge write has already happened, so failing to
    record the count must not turn a successful fold into an exception. The run
    row stays visibly incomplete instead, which the doctor check surfaces.
    """
    if not sweep_run_id:
        return
    try:
        TicketSweepRun.objects.record_change(run_id=sweep_run_id, issue_url=issue_url)
    except Exception:  # the write landed, so a bookkeeping failure must not undo it
        logger.warning(
            "issue-hygiene: could not record %s against sweep run %s", issue_url, sweep_run_id, exc_info=True
        )
