"""A run records the step of its own phase; the tests' pass and the review are recorded from a result."""

import pytest

from teatree.core.gates.run_step_gate import JUDGED_TRANSITIONS, Step, StepName, run_step_refusal
from teatree.core.modelkit.phases import CANONICAL_PHASES, phase_transition
from teatree.core.models.ticket_transition_labels import TICKET_TRANSITION_LABELS

_STEPS = {
    "planning": {"plan"},
    "scoping": {"scope"},
    "coding": {"code"},
    "testing": set(),
    "reviewing": {"mark_review_no_action"},
    "shipping": {"ship"},
    "retro": {"retrospect"},
    "requesting_review": {"request_review"},
    "e2e": set(),
    "e2e_reviewing": set(),
    "debugging": set(),
    "coordinating": set(),
    "": set(),
}


def _named_by(phase: str, *, for_an_admin: bool = False) -> set[str]:
    return {
        name
        for name in TICKET_TRANSITION_LABELS
        if not run_step_refusal(Step(StepName.TRANSITION, name), phase=phase, for_an_admin=for_an_admin)
    }


@pytest.mark.parametrize("phase", sorted(_STEPS))
def test_a_run_names_the_transitions_of_its_own_phase_only(phase: str) -> None:
    assert _named_by(phase) == _STEPS[phase]


def test_every_phase_of_the_ladder_is_decided_here() -> None:
    assert set(CANONICAL_PHASES) <= set(_STEPS)


def test_an_admins_coordinator_names_every_transition_but_the_judged_ones() -> None:
    assert _named_by("coordinating", for_an_admin=True) == set(TICKET_TRANSITION_LABELS) - JUDGED_TRANSITIONS


@pytest.mark.parametrize("phase", sorted(CANONICAL_PHASES))
def test_a_run_visits_its_own_phase_unless_that_phase_is_judged(phase: str) -> None:
    others = [other for other in CANONICAL_PHASES if other != phase]

    assert bool(run_step_refusal(Step(StepName.PHASE, phase), phase=phase)) is (
        phase_transition(phase) in JUDGED_TRANSITIONS
    )
    assert all(run_step_refusal(Step(StepName.PHASE, other), phase=phase) for other in others)


def test_a_short_verb_names_the_same_phase() -> None:
    assert run_step_refusal(Step(StepName.PHASE, "code"), phase="coding") == ""
    assert run_step_refusal(Step(StepName.PHASE, " Review "), phase="coding")


def test_a_write_that_names_no_step_is_not_judged_here() -> None:
    assert run_step_refusal(None, phase="") == ""
