"""Whether a pending booking may still start: a booking grants no right to start after the evidence changes."""

from typing import TYPE_CHECKING

from django.utils import timezone

from teatree.core.admission.measured_runtime import recorded_loop_danger
from teatree.core.factory.yield_gate import start_brake_denial
from teatree.core.managers_admission import RunPlaces, in_loop_lane

if TYPE_CHECKING:
    from teatree.core.managers_task_claim import ClaimCandidate


def start_denial(task: "ClaimCandidate", *, claiming: bool = False) -> str | None:
    """A pending booking grants no right to start after the evidence changes."""
    if refusal := start_brake_denial(task, claiming=claiming):
        return refusal
    if RunPlaces.checkout_held_by_another(task.pk, timezone.now()):
        return "another worker holds the checkout"
    return recorded_loop_danger() if claiming and in_loop_lane(task.phase, task.pk) else None
