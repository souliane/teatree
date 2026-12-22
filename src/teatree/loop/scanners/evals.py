"""Queue the behavioral eval task on the ``evals`` Loop row's cadence, and at once for an unmeasured commit."""

from collections.abc import Callable
from dataclasses import dataclass, field

from django.utils import timezone

from teatree.core.forge_url import LoopAnchorScheme
from teatree.core.modelkit.phases import EVALS_PHASE
from teatree.generation import current_generation
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.phase_cadence import PhaseCadence
from teatree.token_report import EvalReserveDecision, local_eval_reserve_decision

NEW_COMMIT_TRIGGER = "new commit"


def commit_has_no_full_run() -> bool:
    """The running image commit has no full-baseline run yet, complete or not; a source checkout never asks."""
    from teatree.core.models import EvalRunRecord

    sha = current_generation()
    return bool(sha) and not EvalRunRecord.objects.full_runs_on(sha).exists()


@dataclass(slots=True)
class EvalsScanner:
    overlay_name: str
    paid_route_open: Callable[[], bool]
    name: str = "evals"
    reserve_met: Callable[[], EvalReserveDecision] = field(default=local_eval_reserve_decision)
    commit_unmeasured: Callable[[], bool] = field(default=commit_has_no_full_run)

    def scan(self) -> list[ScanSignal]:
        cadence = PhaseCadence(self.overlay_name, phase=EVALS_PHASE)
        if not self.overlay_name:
            return cadence.hold("no overlay anchor", kind="evals.held", retry=True)
        trigger, signals = cadence.gate(now=timezone.now(), held_kind="evals.held", not_due_kind="evals.not_due")
        if trigger is None:
            if cadence.in_flight_exists() or not self.commit_unmeasured():
                return signals
            trigger = NEW_COMMIT_TRIGGER
        reserve = self.reserve_met()
        if not reserve.met and not self.paid_route_open():
            # A capacity hold grades nothing and keeps the coverage owed; the retry re-asks next fire.
            kind = "evals.parked" if reserve.stale else "evals.held"
            return cadence.hold(reserve.reason or "eval reserve unmet", kind=kind, retry=True)
        task = cadence.queue_task(
            placeholder_issue_url=LoopAnchorScheme.EVAL_LOCAL.url(self.overlay_name),
            agent_id=f"evals-{self.overlay_name}",
            execution_reason=f"Scheduled behavioral evals ({trigger}) run by the factory loop",
            subject=f"Behavioral evals: {self.overlay_name}",
            log_label="EvalsScanner",
        )
        return cadence.handover(
            task,
            ScanSignal(
                kind="evals.queued",
                summary=f"behavioral evals queued for {self.overlay_name} (trigger: {trigger})",
                payload={
                    "overlay": self.overlay_name,
                    "phase": EVALS_PHASE,
                    "task_id": task.pk if task is not None else None,
                    "trigger": trigger,
                },
            ),
            held_kind="evals.held",
        )


__all__ = ["EvalsScanner"]
