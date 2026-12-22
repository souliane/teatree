"""Isolate a headless verdict review from the runtime source clone."""

import logging
import shutil
import tempfile
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from teatree.agents._runner_options import _resolve_task_cwd
from teatree.agents.session_lineage import resumable_lineage
from teatree.config.checkout_roots import checkout_roots
from teatree.core.gates.main_clone_env import is_managed_main_clone
from teatree.core.modelkit.phase_tools import VERDICT_REVIEW_PHASES
from teatree.core.modelkit.phases import normalize_phase
from teatree.core.models import Task
from teatree.core.models.review_target import pin_review_attempt_head, review_target_for_task
from teatree.core.worktree import clone_paths
from teatree.utils.git import worktree_remove
from teatree.utils.pr_ref import PrRef
from teatree.utils.review_checkout import ReviewCheckoutDirectory, add_review_worktree_at_head
from teatree.utils.run import TimeoutExpired

logger = logging.getLogger(__name__)


def _reset_review_scratch(scratch: Path, source: Path | None) -> None:
    if scratch.is_symlink():
        message = f"review scratch is a symlink: {scratch}"
        raise OSError(message)
    if scratch.exists():
        head = scratch / "head"
        if source is not None and (head / ".git").is_file() and not worktree_remove(repo=str(source), path=str(head)):
            message = f"could not remove stale review checkout: {head}"
            raise OSError(message)
        shutil.rmtree(scratch)
    scratch.mkdir(mode=0o700)


@contextmanager
def provisioned_review_checkout(task: Task, *, phase: str) -> Generator[str | None]:
    """A private checkout isolating this review from the runtime clone, or ``None`` to keep the existing cwd.

    The head is pinned for every verdict-review phase.
    """
    if normalize_phase(phase or task.phase) not in VERDICT_REVIEW_PHASES:
        yield None
        return
    pin_review_attempt_head(task)
    existing = _resolve_task_cwd(task)
    if existing is not None and not is_managed_main_clone(existing):
        yield None
        return
    roots = checkout_roots()
    base = next((root for root in roots.disposable if root.is_dir()), None)
    lineage = resumable_lineage(task)
    source_task = lineage[-1] if lineage else task
    scratch = Path(base or tempfile.gettempdir()) / f"t3-review-task-{source_task.pk}"
    target = review_target_for_task(task)
    source = clone_paths.matching_clone(target.slug) if target is not None else None
    _reset_review_scratch(scratch, source)
    try:
        ref = PrRef(target.slug, target.pr_id, target.host_kind).head_ref if target is not None else ""
        checkout = ""
        if source is not None and target is not None and target.head_sha and ref and roots.allows(scratch):
            try:
                checkout = add_review_worktree_at_head(
                    str(source),
                    ref=ref,
                    expected_sha=target.head_sha,
                    base_dir=ReviewCheckoutDirectory(str(scratch), "head"),
                )
            except (OSError, RuntimeError, ValueError, TimeoutExpired) as exc:
                logger.warning("Could not provision review checkout for task %s: %s", task.pk, exc)
        try:
            yield checkout or str(scratch)
        finally:
            if checkout and source is not None and not worktree_remove(repo=str(source), path=checkout):
                logger.warning("Could not remove review checkout %s for task %s", checkout, task.pk)
    finally:
        if scratch.exists():
            try:
                shutil.rmtree(scratch)
            except OSError as exc:
                logger.warning("Could not remove review scratch %s for task %s: %s", scratch, task.pk, exc)
