import re
from contextlib import nullcontext
from typing import TYPE_CHECKING

from teatree.config.loader import clone_root
from teatree.core.overlay_loader import get_overlay_for_worktree
from teatree.core.overlays.runtime import command_argv, command_cwd, command_env
from teatree.core.provision.step_runner import code_steps_refusal, run_provision_steps
from teatree.core.runners.base import RunnerBase, RunnerResult
from teatree.core.worktree.worktree_env import compose_project
from teatree.path_helpers import PathHelpers
from teatree.types import ProvisionStep
from teatree.utils.env import environ
from teatree.utils.git_containment.checkout_content import CheckoutContentRefusedError, checkout_content_refusal
from teatree.utils.run import run_streamed
from teatree.utils.singleton import AlreadyRunningError, singleton

if TYPE_CHECKING:
    from teatree.core.models import Worktree
    from teatree.core.overlay import OverlayBase


class ServiceLauncher(RunnerBase):
    """Runs a worktree host service, always after its pre-run steps.

    The only supported way to run a service. ``runtime.run_commands`` is reachable
    only through here, so a caller cannot run a service without its
    prerequisites — the drift that lets a run command skip
    its pre-run steps is structurally impossible: the command
    and its pre-run steps are bound together in one place instead of being
    re-decided by every caller.

    Development and production frontend builds share one slot for the whole workspace, including their
    prerequisites. The lock is on the shared clone directory so worktrees and run pods with private home
    directories contend for the same slot. Every service also keeps its per-worktree duplicate-launch guard.
    """

    def __init__(self, worktree: "Worktree", service: str, *, overlay: "OverlayBase | None" = None) -> None:
        self.worktree = worktree
        self.service = service
        self.overlay = overlay or get_overlay_for_worktree(worktree)

    @staticmethod
    def _collect_steps(overlay: "OverlayBase", worktree: "Worktree", services: list[str]) -> list[ProvisionStep]:
        seen: set[str] = set()
        steps: list[ProvisionStep] = []
        for service in services:
            for step in overlay.pre_run_steps(worktree, service):
                if step.name in seen:
                    continue
                seen.add(step.name)
                steps.append(step)
        return steps

    @classmethod
    def prepare_all(cls, worktree: "Worktree", services: list[str], *, overlay: "OverlayBase | None" = None) -> None:
        overlay = overlay or get_overlay_for_worktree(worktree)
        steps = cls._collect_steps(overlay, worktree, services)
        cls._refuse(steps, f"the pre-run steps of {worktree.worktree_path}")
        run_provision_steps(steps, stop_on_required_failure=False)

    def prepare(self, *, strict: bool = False) -> None:
        steps = self._collect_steps(self.overlay, self.worktree, [self.service])
        self._refuse(steps, f"the pre-run steps of {self.service} in {self.worktree.worktree_path}")
        report = run_provision_steps(steps, stop_on_required_failure=strict)
        if strict and not report.success:
            raise RuntimeError(report.summary())

    @staticmethod
    def _refuse(steps: list[ProvisionStep], what: str) -> None:
        if refused := code_steps_refusal(steps, what):
            raise CheckoutContentRefusedError(refused)

    def _lock_name(self) -> str:
        """Per-(worktree, service) singleton key; sanitised for a filename."""
        raw = f"service-launch-{compose_project(self.worktree)}-{self.service}"
        return re.sub(r"[^A-Za-z0-9_.-]", "_", raw)

    def run(self) -> RunnerResult:
        if refused := checkout_content_refusal(f"launching {self.service} of {self.worktree.worktree_path}"):
            return RunnerResult(ok=False, detail=refused)
        workspace = clone_root().resolve() if self.service in {"build-frontend", "build-frontend-prod"} else None
        capacity = (
            PathHelpers.directory_lock(workspace, blocking=False)
            if workspace is not None
            else nullcontext(enter_result=True)
        )
        try:
            with singleton(self._lock_name()), capacity as available:
                if not available:
                    return RunnerResult(
                        ok=False,
                        detail=f"Cannot lock {workspace} for {self.service}. A frontend build may be in flight "
                        "or the shared workspace may be unavailable.",
                    )
                return self._run_locked()
        except AlreadyRunningError as exc:
            # A build for this exact (worktree, service) is already running.
            # Refuse rather than launch a competing build that would race on the
            # shared output dir (the empty-`dist/` failure).
            return RunnerResult(
                ok=False,
                detail=(
                    f"{self.service} already in flight for this worktree (PID {exc.pid}) — skipping duplicate launch"
                ),
            )

    def _run_locked(self) -> RunnerResult:
        self.prepare()
        cmd = self.overlay.run_commands(self.worktree).get(self.service)
        if not (args := command_argv(cmd)):
            return RunnerResult(ok=False, detail=f"no run command configured for {self.service!r}")
        env = {**environ(), **extra} if (extra := command_env(cmd)) else None
        rc = run_streamed(args, cwd=command_cwd(cmd), env=env, check=False)
        return RunnerResult(ok=rc == 0, detail=f"{self.service} finished (rc={rc})")
