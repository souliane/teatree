"""Phases executed deterministically, never as a generic agent spawn.

Most headless phases are agentic: the runner builds a ticket-work brief and drives a
model through it. A few are not — they are fixed data transformations that happen to be
scheduled as ``Task`` rows so a loop scanner does not have to run an LLM inline (``no
synchronous LLM in scan()``). Dispatching one of those through the agentic path hands it
the generic *"Work on ticket N — check git log, code, test, run ``t3 tool
verify-gates``"* brief, which contradicts its least-privilege toolset: the brief demands
the shell the phase is (correctly) denied, so the agent follows its own stop-rule,
records ``needs_user_input`` and parks.

Both headless entry points consult this registry — the ``tasks work-next`` command AND
the django-tasks worker ``core.tasks.execute_task``. It lives in the domain layer
because both callers must reach it, and registration is INVERTED (mirroring
:mod:`teatree.core.agent_runner`): a runner that needs the model seam lives in
``teatree.agents`` and registers itself at app-ready, so ``core`` never imports the
higher layer.
"""

import logging
import traceback
from collections.abc import Callable, Mapping
from datetime import timedelta
from typing import TYPE_CHECKING

from django.core.exceptions import ImproperlyConfigured
from django.utils import timezone

from teatree.core.modelkit.phases import normalize_phase
from teatree.core.models import Task, TaskAttempt
from teatree.core.models.usage_window_state import ADMISSION_HELD_PREFIX
from teatree.core.overlay_loader import get_overlay_for_ticket

if TYPE_CHECKING:
    from teatree.core.models.types import JSONObject

logger = logging.getLogger(__name__)

#: A runner takes the claimed task and returns the human-readable outcome line(s) it
#: wants recorded on the ``TaskAttempt``. Raising is fine — the caller records the
#: traceback as a failed attempt, the same contract the agentic path has.
PhaseRunner = Callable[[Task], str]

_RUNNERS: dict[str, PhaseRunner] = {}
DEFERRED_PHASE_RETRY = timedelta(minutes=10)
#: A phase still waiting this long after it first waited fails, so the wait reaches the failed queue.
DEFERRED_PHASE_LIMIT = timedelta(hours=12)
DEFERRED_HOLD = "deferred: "


class DeterministicPhaseRefusedError(RuntimeError):
    """A phase ran its checks and can name why it could not complete."""


class DeterministicPhaseDeferredError(RuntimeError):
    """The evidence a phase reads is still being made, so the task waits and is read again; nothing failed."""


def register_phase_runner(phase: str, runner: PhaseRunner) -> None:
    """Register *runner* as the deterministic implementation of *phase*."""
    _RUNNERS[normalize_phase(phase)] = runner


def deterministic_phase_runner(phase: str) -> PhaseRunner | None:
    """The deterministic runner for *phase*, or ``None`` when it dispatches agentically."""
    return _RUNNERS.get(normalize_phase(phase))


def _phase_result(task: Task) -> Mapping[str, object] | None:
    runner = deterministic_phase_runner(task.phase)
    if runner is not None:
        return {"summary": runner(task)}
    try:
        overlay = get_overlay_for_ticket(task.ticket)
    except ImproperlyConfigured:
        return None
    return overlay.deterministic_phase_result(task)


def run_deterministic_phase(task: Task) -> dict[str, str] | None:
    """Execute *task* deterministically when its phase is non-agentic, else ``None``.

    A phase is non-agentic when a runner is registered for it or the ticket's overlay returns its result
    (:meth:`~teatree.core.overlays.review.ReviewHooks.deterministic_phase_result`). Failures are recorded through the
    same durable recorder as the agentic path, so a raise never leaves the task stuck CLAIMED. ``None`` means
    dispatch agentically.
    """
    try:
        result = _phase_result(task)
    except DeterministicPhaseRefusedError as exc:
        return _record_phase_failure(task, str(exc))
    except DeterministicPhaseDeferredError as exc:
        return _defer(task, str(exc))
    except Exception:  # noqa: BLE001 — a deterministic-phase failure is recorded durably, never escapes.
        logger.warning("Task %s: deterministic phase %r raised", task.pk, task.phase)
        return _record_phase_failure(task, traceback.format_exc())
    if result is None:
        return None
    from teatree.core.models.task_testing_gate import refused_testing_result

    if refusal := refused_testing_result(task, result):
        task.complete_with_attempt(exit_code=1, error=refusal, result=dict(result))
        return {"exit_code": "1", "phase_error": refusal}
    attempt = task.complete_with_attempt(exit_code=0, result=dict(result))
    return {"exit_code": "0", "attempt_id": str(attempt.pk)}


def _defer(task: Task, reason: str) -> dict[str, str]:
    now = timezone.now()
    first = task.attempts.filter(error__startswith=f"{ADMISSION_HELD_PREFIX}{DEFERRED_HOLD}").order_by("pk").first()
    if first is not None and now - first.started_at >= DEFERRED_PHASE_LIMIT:
        hours = DEFERRED_PHASE_LIMIT.total_seconds() / 3600
        return _record_phase_failure(task, f"{reason}; still so {hours:g} hours after it first waited")
    task.park(not_before=now + DEFERRED_PHASE_RETRY)
    TaskAttempt.objects.record_admission_hold(task.pk, f"{DEFERRED_HOLD}{reason}", release_seat=True, own_park=True)
    return {"skipped": reason}


def _record_phase_failure(task: Task, reason: str) -> dict[str, str]:
    result: JSONObject = {"phase_error": reason}
    task.complete_with_attempt(exit_code=1, error=reason, result=result)
    return {"exit_code": "1", "phase_error": reason}


__all__ = [
    "DeterministicPhaseDeferredError",
    "DeterministicPhaseRefusedError",
    "PhaseRunner",
    "deterministic_phase_runner",
    "register_phase_runner",
    "run_deterministic_phase",
]
