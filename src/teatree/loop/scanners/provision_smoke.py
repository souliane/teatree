"""Periodic provision-smoke scanner.

Companion to the ``t3 dogfood overlay-provision-smoke`` management
command: the loop queues a ``dogfood_smoke`` task once per fire of the
daily ``dogfood`` ``Loop`` row so latent CLI bugs in the overlay
provision path surface in the loop, not in the user's next E2E
session. One of the periodic task-queuing family that share
:class:`teatree.loop.scanners.phase_cadence.PhaseCadence` — a fixed-rate
platform behaviour, not coupled to delivery velocity.

The scanner only *schedules*; the dispatcher picks up the queued task
and shells out to ``t3 dogfood overlay-provision-smoke``. Failures DM
the user via :mod:`teatree.core.notify` from inside the management command,
so the scanner has no responsibility for the verdict pipeline beyond
queueing the task its row asked for.
"""

from dataclasses import dataclass
from typing import TYPE_CHECKING

from django.utils import timezone

from teatree.core.forge_url import LoopAnchorScheme
from teatree.core.modelkit.phases import DOGFOOD_SMOKE_PHASE
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.phase_cadence import PhaseCadence
from teatree.skill_support.demands import DOGFOOD_SMOKE_SKILL

if TYPE_CHECKING:
    from collections.abc import Callable


@dataclass(slots=True)
class ProvisionSmokeScanner:
    """Queue a periodic ``dogfood_smoke`` task per overlay anchor.

    Configuration fields are passed explicitly (rather than read from a
    global at scan time) so test setup is deterministic and the wiring
    layer is the single place that resolves
    :class:`teatree.config.UserSettings`. The on/off decision is the ``dogfood``
    ``Loop`` row and the active preset; the scanner itself always scans when invoked.
    """

    overlay_name: str
    skill: str
    name: str = "provision_smoke"

    def scan(self) -> list[ScanSignal]:
        if not self.overlay_name:
            return PhaseCadence(self.overlay_name, phase=DOGFOOD_SMOKE_PHASE).hold(
                "no overlay anchor", kind="dogfood_smoke.held", retry=True
            )
        cadence = PhaseCadence(self.overlay_name, phase=DOGFOOD_SMOKE_PHASE)
        trigger, signals = cadence.gate(
            now=timezone.now(), held_kind="dogfood_smoke.held", not_due_kind="dogfood_smoke.not_due"
        )
        if trigger is None:
            return signals

        task = cadence.queue_task(
            placeholder_issue_url=LoopAnchorScheme.DOGFOOD_SMOKE.url(self.overlay_name),
            agent_id=f"dogfood-smoke-{self.overlay_name}",
            execution_reason=f"Periodic provision smoke ({trigger}) via skill: {self.skill}",
            subject=f"Provision smoke: {self.overlay_name}",
            log_label="ProvisionSmokeScanner",
        )
        return cadence.handover(
            task,
            ScanSignal(
                kind="dogfood_smoke.queued",
                summary=f"dogfood smoke queued for {self.overlay_name} (trigger: {trigger})",
                payload={
                    "overlay": self.overlay_name,
                    "skill": self.skill,
                    "phase": DOGFOOD_SMOKE_PHASE,
                    "task_id": task.pk if task is not None else None,
                    "trigger": trigger,
                },
            ),
            held_kind="dogfood_smoke.held",
        )


def build_provision_smoke_scanner(
    *,
    resolve_target: "Callable[[], str]",
    resolve_core_owner: "Callable[[], str | None]",
) -> "ProvisionSmokeScanner | None":
    """Resolve the overlay's declared smoke target + the core-owner overlay into a wired scanner.

    The overlay's ``dogfood_smoke_target`` is the explicit pin; without one the smoke runs against the
    overlay that owns core's checkout, and is not built when no registered overlay does. The
    callables are injected so global_scanner_factories keeps wiring lean and tests can stub each
    layer independently.
    """
    overlay_name = resolve_target() or resolve_core_owner()
    if not overlay_name:
        return None
    return ProvisionSmokeScanner(
        overlay_name=overlay_name,
        skill=DOGFOOD_SMOKE_SKILL,
    )


__all__ = [
    "DOGFOOD_SMOKE_PHASE",
    "ProvisionSmokeScanner",
    "build_provision_smoke_scanner",
]
