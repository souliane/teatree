import logging

from teatree.core.models import Worktree
from teatree.core.overlay import OverlayBase
from teatree.core.overlay_loader import get_overlay_for_worktree
from teatree.core.runners.base import RunnerBase, RunnerResult
from teatree.utils.git_containment.checkout_content import checkout_content_refusal

logger = logging.getLogger(__name__)


class WorktreeVerifyRunner(RunnerBase):
    """Run overlay health checks and record service URLs on the worktree.

    Executes after ``Worktree.verify()`` flips SERVICES_UP → READY. Each
    overlay-declared check runs once; failures are listed in the result
    detail without raising so the worker treats verify as best-effort.
    """

    def __init__(self, worktree: Worktree, *, overlay: OverlayBase | None = None) -> None:
        self.worktree = worktree
        self.overlay = overlay or get_overlay_for_worktree(worktree)

    def run(self) -> RunnerResult:
        checks = self.overlay.health_checks(self.worktree)
        if checks and (refused := checkout_content_refusal(f"the health checks of {self.worktree.worktree_path}")):
            return RunnerResult(ok=False, detail=refused)
        failures: list[str] = []
        for check in checks:
            try:
                if not check.check():
                    failures.append(check.name)
                    logger.warning("Health check failed: %s — %s", check.name, check.description)
            except Exception:
                failures.append(check.name)
                logger.exception("Health check error: %s", check.name)

        if failures:
            return RunnerResult(ok=False, detail=f"failed: {', '.join(failures)}")
        return RunnerResult(ok=True, detail=f"{len(checks)} check(s) ok")
