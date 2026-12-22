"""Every gate finding nobody has decided becomes ONE question, exactly once.

The doctor only prints: nothing in ``cli/doctor/`` creates a Ticket, a Task or a Question. A
question reaches the owner.

**The sink is a question, not an issue.** The inert report says so itself — "each line above is
a decision nobody has made" — and a decision is a question. Questions are already surfaced to
the owner and do not touch the factory-authored-ticket cap, which matters: one issue per finding
would flood the backlog.

**One question covers the whole undecided SET.** Per-gate questions would give the
owner a list to work through rather than a call to make — the whole
set is one decision, taken once. Dedup is not designed here, it is used:
:attr:`~teatree.core.models.deferred_question.DeferredQuestion.dedupe_marker` is the
escalate-once guard, and the marker fingerprints the SET, so an unchanged set asks once and a
set that gains or loses a gate is a new decision rather than a silence.

Only a finding the report calls a FAULT — ``intent=UNDECIDED``, nobody decided to leave the gate
off — joins the batch. A ``STAGED`` entry cites the issue or date the call was made, so the
decision exists and asking again would be noise. That split is already in the data.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from teatree.config.gate_evidence import GateEvidence
from teatree.core.asking.decision_markers import INERT_GATE_PREFIX as MARKER_PREFIX
from teatree.core.modelkit.card_subject import CardSubject
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import CardOption, QuestionCard
from teatree.loop.scanners.base import ScanSignal

if TYPE_CHECKING:
    from teatree.core.factory.feature_inertness import InertFeature


#: Namespaces the marker so a gate question can never collide with a repair one.

_CARD = QuestionCard(
    decision=AdminDecision.ARCHITECTURE,
    checked=("Each of them is switched off and nobody recorded a decision to leave it off.",),
    blocker="Switching a check on or removing it changes how the factory behaves.",
    why="I would switch each one on, record why it stays off, or remove it.",
    options=(
        CardOption("Yes, decide for me", "I make the call for each one and tell you what changed.", recommended=True),
        CardOption("No, I decide", "I leave them all off until you say what to do."),
    ),
    about=CardSubject.factory("The factory checks that are switched off"),
)


@dataclass(slots=True)
class InertGateQuestionScanner:
    """Raise one deduped question covering every gate finding nobody has decided."""

    #: Re-points the declaration away from the live registry — what lets a test declare a gate
    #: that has deliberately never shipped, and the only way to prove the expected set comes
    #: from the declaration rather than from the settings being measured.
    registry: Mapping[str, GateEvidence] | None = field(default=None)
    name: str = "inert_gate_questions"

    def scan(self) -> list[ScanSignal]:
        from teatree.core.factory.feature_inertness import feature_inertness
        from teatree.core.models.deferred_question import DeferredQuestion
        from teatree.core.models.question_text import question_fingerprint

        undecided = sorted((f for f in feature_inertness(self.registry) if f.is_fault), key=lambda f: f.setting)

        if not undecided:
            return []

        settings = [finding.setting for finding in undecided]
        DeferredQuestion.record(
            f"Can I decide what to do with the {len(undecided)} shipped checks that are switched off?",
            dedupe_marker=f"{MARKER_PREFIX}{question_fingerprint(' '.join(settings))}",
            card=_CARD,
            private_context={"settings": settings},
        )
        return [
            ScanSignal(
                kind="gate.undecided",
                summary=_summary(undecided),
                payload={"settings": settings, "count": len(settings)},
            )
        ]


def _summary(undecided: list["InertFeature"]) -> str:
    lines = "\n".join(f"  - {finding.setting}: {finding.detail}" for finding in undecided)
    return (
        f"{len(undecided)} shipped gates are off and nobody recorded a decision to leave them off. "
        f"For each: arm it, record it as deliberately staged with the reason, or delete it.\n{lines}"
    )


__all__ = ["MARKER_PREFIX", "InertGateQuestionScanner"]
