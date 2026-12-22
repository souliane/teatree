from dataclasses import dataclass
from types import MappingProxyType

ARCHITECTURAL_REVIEW_PHASE = "architectural_review"
BACKLOG_SWEEP_PHASE = "backlog_sweep"
DIRECTIVE_INTERPRETING_PHASE = "directive_interpreting"
DOGFOOD_SMOKE_PHASE = "dogfood_smoke"
DOCS_REFRESH_PHASE = "docs_refresh"
EVALS_PHASE = "evals"
SCANNING_NEWS_PHASE = "scanning_news"
DREAM_LOOP_NAME = "dream"
SHIP_LOOP_NAME = "ship"


@dataclass(frozen=True, slots=True)
class LoopRunDuty:
    phases: tuple[str, ...] = ()
    contextual_phases: tuple[str, ...] = ()


LOOP_RUN_DUTIES = MappingProxyType(
    {
        "arch_review": LoopRunDuty((ARCHITECTURAL_REVIEW_PHASE,)),
        "backlog_sweep": LoopRunDuty((BACKLOG_SWEEP_PHASE, "triage_assessing")),
        "directive_loop": LoopRunDuty((DIRECTIVE_INTERPRETING_PHASE,)),
        "docs_refresh": LoopRunDuty((DOCS_REFRESH_PHASE,)),
        "dogfood": LoopRunDuty((DOGFOOD_SMOKE_PHASE,)),
        DREAM_LOOP_NAME: LoopRunDuty(),
        "evals": LoopRunDuty((EVALS_PHASE,)),
        "news": LoopRunDuty((SCANNING_NEWS_PHASE,)),
        SHIP_LOOP_NAME: LoopRunDuty(contextual_phases=("planning", "reviewing")),
    }
)

PERIODIC_PHASE_KINDS = MappingProxyType(
    {phase: kind for kind, duty in LOOP_RUN_DUTIES.items() for phase in duty.phases}
)
PERIODIC_LOOP_PHASES = frozenset(PERIODIC_PHASE_KINDS)
CONTEXTUAL_LOOP_PHASES = frozenset(phase for duty in LOOP_RUN_DUTIES.values() for phase in duty.contextual_phases)
LOOP_RUN_KINDS = frozenset(LOOP_RUN_DUTIES)
