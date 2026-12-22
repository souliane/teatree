"""Before a run starts, the worker readies what its slot cannot reach; a run whose phase commits waits or asks here."""

import logging
from pathlib import Path

from teatree.agent_sandbox.dispatch_settlement import (
    PARK_DEFERRALS,
    PARK_SECONDS,
    fail_dispatch,
    park_dispatch,
    times_parked,
)
from teatree.agent_sandbox.hook_mirrors import Unmirrored, mirror_hook_repos
from teatree.core.modelkit.phase_tools import phase_writes_checkout
from teatree.core.models import Task, TaskAttempt
from teatree.core.models.blocked_step import BlockedCause, BlockedStep, blocked
from teatree.forge_identity.forge_auth import GITLAB_HOST
from teatree.forge_identity.types import Action, RefusalError
from teatree.merge_gates.mandatory_e2e_ticket_repos import project_path_of

logger = logging.getLogger(__name__)

UNMIRRORED_MARKER = "the worker could not mirror a hook repository the run's commits need"
REMEDY = "give the factory bot read access to it, or pin a hook repository it can read"


def _unmirrored(task: Task) -> list[Unmirrored]:
    worktrees = list(task.ticket.worktrees.all())
    if not any(worktree.worktree_path and Path(worktree.worktree_path).is_dir() for worktree in worktrees):
        return []
    projects = sorted({project_path_of(worktree.repo_path) for worktree in worktrees} - {""})
    return [unmirrored for project in projects for unmirrored in mirror_hook_repos(project)]


def capability_park(task: Task) -> TaskAttempt | None:
    unmirrored = _unmirrored(task)
    for missing in unmirrored:
        logger.warning("task %s: %s at %s was not mirrored: %s", task.pk, missing.project, missing.rev, missing.cause)
    if not unmirrored or not phase_writes_checkout(task.phase):
        return None
    lasting = [missing for missing in unmirrored if missing.lasting]
    if not lasting and times_parked(task, UNMIRRORED_MARKER) < PARK_DEFERRALS:
        named = ", ".join(f"{missing.project} ({missing.cause})" for missing in unmirrored)
        return park_dispatch(task, f"{UNMIRRORED_MARKER}: {named}", seconds=PARK_SECONDS)
    cause = (lasting or unmirrored)[0]
    _ask_for(task, cause)
    missing = f"its prek pins {cause.project} at {cause.rev}, which the worker could not fetch: {cause.cause}"
    return fail_dispatch(task, str(RefusalError(Action.HOOK_CLONE, cause.project, missing, remedy=REMEDY)))


def _ask_for(task: Task, missing: Unmirrored) -> None:
    name = missing.project.rsplit("/", 1)[-1]
    blocked(
        BlockedStep(
            cause=BlockedCause.MISSING_CAPABILITY,
            subject=f"the hook repository {name}",
            ask=f"Can the factory bot be given read access to the hook repository {name}?",
            stuck=f"The run cannot commit: its checks need the hook repository {name}, and the worker cannot fetch it.",
            checked=(
                f"The worker's fetch of {name} ended with: {missing.failure.value}.",
                "Reply Access given once the bot can read it, and the run starts again with your reply attached.",
            ),
            links=((f"the hook repository {name}", f"https://{GITLAB_HOST}/{missing.project}"),),
            task=task,
            occurrence=str(task.pk),
        )
    )
