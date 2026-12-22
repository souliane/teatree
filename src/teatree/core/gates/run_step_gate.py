"""The steps of its ticket a run may record itself; whoever does a step is the one who records it.

That the tests passed and that a review was done is read from the result of the run that did it, which the recorder
judges first. So no run names those steps: not the admin's coordinator, and not the run of that phase either. Any other
run names the step of its own phase. The coordinator an admin asked also does what the admin's words say with a ticket:
sets it aside, sends it back, reopens it.
"""

from collections.abc import Mapping
from enum import StrEnum
from typing import Final, NamedTuple

from teatree.core.modelkit.phases import normalize_phase, phase_transition

#: The transitions that say the tests passed or the review was done.
JUDGED_TRANSITIONS: Final = frozenset({"test", "review", "reconcile_reviewed", "mark_reviewed_externally"})
#: What a phase's run may name beside the one transition of its phase; its result takes every other route itself.
_ALSO_OF_THE_PHASE: Final[Mapping[str, frozenset[str]]] = {"reviewing": frozenset({"mark_review_no_action"})}
_QUEUE_IT: Final = "queue a task of that phase with `t3 <overlay> tasks create` and say so in your result"
_SAY_WHY: Final = "say in your result what should happen to the ticket and why"


class StepName(StrEnum):
    """How a command or a tool names the step: by the transition, or by the phase it records as visited."""

    TRANSITION = "transition"
    PHASE = "phase"


class Step(NamedTuple):
    kind: StepName
    named: str


def run_step_refusal(step: tuple[StepName, str] | None, *, phase: str, for_an_admin: bool = False) -> str:
    """Why a run of *phase* may not record *step*; empty when the step is its own, or none is named.

    *for_an_admin* is the coordinator an admin asked, naming a transition.
    """
    if step is None:
        return ""
    kind, named = step
    own = normalize_phase(phase)
    visited = normalize_phase(named)
    transition = named if kind is StepName.TRANSITION else phase_transition(visited)
    if transition in JUDGED_TRANSITIONS:
        return f"{named!r} is recorded from the result of the run that does it: {_QUEUE_IT}"
    if kind is StepName.PHASE:
        is_own = bool(own) and visited == own
    else:
        is_own = for_an_admin or (bool(named) and named in {phase_transition(own), *_ALSO_OF_THE_PHASE.get(own, ())})
    return "" if is_own else f"{named!r} is not a step of this {own or 'unnamed'} run: {_SAY_WHY}"
