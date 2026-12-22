"""A run that staged its change but could not commit it: the worker commits it once, gated by the checkout's hooks.

The commit is made only in the checkout the task holds, on its own ticket branch, only once the run was judged up to
the point where its sole gap is that the change is uncommitted, and it is taken back when the result is then refused.
"""

import logging
from dataclasses import dataclass
from pathlib import Path

from teatree.agents.result_schema import AgentResultBlob
from teatree.core.modelkit.phases import normalize_phase
from teatree.core.models import Task
from teatree.core.models.worktree_occupancy import held_dispatch_checkout, task_holder_id
from teatree.core.worktree.checkout_gitdir import never_a_ticket_checkout
from teatree.utils import git_run
from teatree.utils.git_containment import gated_write
from teatree.utils.run import CommandFailedError, TimeoutExpired

logger = logging.getLogger(__name__)

COMMIT_PHASES = frozenset({"coding", "debugging"})
COMMIT_TIMEOUT_SECONDS = 600
#: On the attempt of a run whose landing was the worker's commit of its staged change; a run's own commit leaves none.
WORKER_COMMIT_KEY = "worker_commit"
TAKE_BACK_FAILED_PREFIX = "worker commit left standing: "
_SUBJECT_CHARS = 72


def _staged_only(checkout: str) -> bool:
    """Something is staged and no tracked file differs from the index, so the commit is exactly what the run staged."""

    def differs(*scope: str) -> bool:
        return not git_run.check(repo=checkout, args=git_run.read_only_diff("--quiet", *scope))

    return differs("--cached") and not differs()


@dataclass(frozen=True, slots=True)
class WorkerCommit:
    """The one commit the worker made of a run's staged change, and the commit it stands on."""

    checkout: str
    sha: str
    parent: str

    def take_back(self) -> str:
        """``""`` once the change is staged again as the run left it, else why the commit still stands.

        The ref moves back only while it still names this commit, so a checkout that moved since is not touched.
        """
        try:
            git_run.run_strict(repo=self.checkout, args=["update-ref", "HEAD", self.parent, self.sha])
        except (CommandFailedError, OSError) as exc:
            logger.warning("The worker's commit %s in %s could not be taken back", self.sha[:12], self.checkout)
            return f"{TAKE_BACK_FAILED_PREFIX}{self.sha[:12]} in {self.checkout} could not be taken back: {exc}"
        return ""


def _committable_checkout(task: Task) -> str:
    """The checkout *task* holds, only while its HEAD is on that checkout's own ticket branch."""
    held = held_dispatch_checkout(task.ticket, holder=task_holder_id(task), holder_session=task.claimed_by_session)
    path = held.worktree_path if held is not None else ""
    if held is None or not path or not Path(path).is_dir():
        return ""
    current = git_run.run_with_status(repo=path, args=["symbolic-ref", "--quiet", "--short", "HEAD"])
    branch = current.stdout.strip() if current.returncode == 0 else ""
    if branch and branch == held.branch and not never_a_ticket_checkout(Path(path), branch):
        return path
    logger.warning("Task %s: the staged change in %s stays uncommitted on %r", task.pk, path, branch or "no branch")
    return ""


def _back_to(checkout: str, parent: str) -> None:
    try:
        git_run.run_strict(repo=checkout, args=["update-ref", "HEAD", parent])
    except (CommandFailedError, OSError):
        logger.exception("The checkout %s could not be put back on %s", checkout, parent[:12])


def commit_staged_work(task: Task, result: AgentResultBlob, *, phase: str) -> WorkerCommit | None:
    """The worker's commit of what *task*'s run left staged in the checkout it holds, or ``None``.

    A commit its hooks refuse, one that does not end in time or one that cannot be read back leaves the checkout on
    the commit it stood on.
    """
    if normalize_phase(phase or task.phase) not in COMMIT_PHASES or not (checkout := _committable_checkout(task)):
        return None
    summary = str(result.get("summary") or "").strip().splitlines()
    subject = (summary[0] if summary else f"Work of task {task.pk}")[:_SUBJECT_CHARS]
    try:
        if not _staged_only(checkout):
            return None
        parent = git_run.run_strict(repo=checkout, args=["rev-parse", "HEAD"])
    except (CommandFailedError, OSError):
        logger.warning("Task %s: the staged change in %s could not be read", task.pk, checkout, exc_info=True)
        return None
    try:
        gated_write.commit(checkout, subject, timeout=COMMIT_TIMEOUT_SECONDS)
        return WorkerCommit(checkout, git_run.run_strict(repo=checkout, args=["rev-parse", "HEAD"]), parent)
    except CommandFailedError as exc:
        logger.warning("Task %s: the staged change in %s was not committed: %s", task.pk, checkout, exc.stderr)
    except (TimeoutExpired, OSError):
        logger.warning("Task %s: the staged change in %s could not be committed", task.pk, checkout, exc_info=True)
    _back_to(checkout, parent)
    return None
