"""Pre-start gate for a local stack: refuse the start while host RAM is at or below the admission floor.

A locally-running worktree (``SERVICES_UP`` / ``READY``) holds a docker stack, language servers,
browsers and CI processes. Reuses the parallel-provision admission gate so the START path and the
``workspace provision`` path share one available-memory floor. Nothing queues a refused start: the
operator re-runs it once memory frees.
"""

from collections.abc import Callable

from teatree.core.gates.provision_admission_gate import check_provision_admission
from teatree.core.models import Worktree


def _worktree_label(worktree: Worktree) -> str:
    extra = worktree.extra if isinstance(worktree.extra, dict) else {}
    path = str(extra.get("worktree_path", ""))
    return path or f"{worktree.repo_path} ({worktree.branch})"


def refuse_start_below_memory_floor(candidate: Worktree | None, *, write_err: Callable[[str], object]) -> None:
    """Exit 1 with the reason when the host memory floor refuses *candidate*'s start; return when it may start."""
    if candidate is None:
        return
    verdict = check_provision_admission()
    if verdict.ok:
        return
    write_err(
        f"  Resource admission refused — not starting {_worktree_label(candidate)}: {verdict.reason}. "
        "Re-run once host memory frees."
    )
    raise SystemExit(1)
