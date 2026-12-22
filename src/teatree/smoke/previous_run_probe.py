"""The previous merged smoke run left nothing behind; this run's own teardown can still be running when it is scored."""

from typing import Final

from teatree.core.models import UnshippedWorkRecord, Worktree
from teatree.smoke.smoke_rubric import BLOCKED, FAILED, NOT_TESTABLE, WORKED, ProbeResult
from teatree.smoke.worker_probes import RunContext
from teatree.ticket_database import database_reclaim

_UNLISTED_FIX: Final = "Read why the worker cannot list the shared database service: its login or its host."
_NO_BRANCH_FIX: Final = "Read why the previous run's ticket names no branch: its checkouts were never provisioned."
_LEFT_FIX: Final = (
    "Tear down the previous run's ticket, and land or remove the work it left: a salvage bundle is not a disposition."
)


def previous_run_reclaimed(context: RunContext) -> ProbeResult:
    previous = context.previous_run
    if previous is None:
        return ProbeResult(NOT_TESTABLE, "no earlier merged smoke run to read")
    try:
        databases = database_reclaim.list_databases(database_reclaim.shared_connection())
    except RuntimeError:
        databases = None
    if databases is None:
        return ProbeResult(BLOCKED, "the shared database service could not be listed", _UNLISTED_FIX)
    if not (branch := str(previous.extra.get("branch", ""))):
        return ProbeResult(BLOCKED, f"the run of ticket {previous.pk} names no branch to look for", _NO_BRANCH_FIX)
    checkouts = Worktree.objects.filter(ticket=previous).count()
    left_databases = sum(database_reclaim.ticket_of(database.name) == previous.pk for database in databases)
    unshipped = (
        UnshippedWorkRecord.objects.filter(branch=branch)
        .exclude(dirty_paths=[], unpushed_commits=[], unreadable="")
        .count()
    )
    evidence = (
        f"run of ticket {previous.pk}: {checkouts} checkouts, {left_databases} databases and "
        f"{unshipped} checkouts with unshipped work left"
    )
    if checkouts or left_databases or unshipped:
        return ProbeResult(FAILED, evidence, _LEFT_FIX)
    return ProbeResult(WORKED, evidence)
