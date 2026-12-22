"""Canonical phase vocabulary — one name set across skills, sessions, FSM.

Skills emit short verbs (``scope``, ``code``, ``test``, ``review``, ``ship``,
``retro``); older code and ``Session._REQUIRED_PHASES`` use gerunds (``testing``,
``reviewing``) and the short ``retro``. ``normalize_phase`` collapses every spelling to
one canonical token (the form already stored in ``Session.visited_phases`` /
``_REQUIRED_PHASES`` so existing rows keep working). ``phase_transition`` maps a phase
to the ``Ticket`` FSM transition method that records it.

This module also owns the per-phase **fan-out** registry:
``FANOUT_BY_PHASE`` maps a ``(role, phase)`` pair to a :class:`PhaseFanout`
spec, and ``resolve_fanout_directive`` renders the directive that the loop
threads into a sub-agent's prompt. The registry parallels
``SUBAGENT_BY_PHASE`` (every fan-out key MUST be a dispatched key); every
registered pair receives its directive.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from types import MappingProxyType

from teatree.config.phase_names import _PHASE_ALIASES, REVIEW_PHASES, normalize_phase, phase_spellings
from teatree.core.modelkit.loop_run_registry import (
    ARCHITECTURAL_REVIEW_PHASE,
    BACKLOG_SWEEP_PHASE,
    DIRECTIVE_INTERPRETING_PHASE,
    DOCS_REFRESH_PHASE,
    DOGFOOD_SMOKE_PHASE,
    EVALS_PHASE,
    PERIODIC_LOOP_PHASES,
    SCANNING_NEWS_PHASE,
)

#: The canonical phase vocabulary — the single source of truth a second
#: hand-maintained set (``Session._REQUIRED_PHASES``) must be validated
#: against so the two cannot drift silently.
CANONICAL_PHASES: frozenset[str] = frozenset(_PHASE_ALIASES)
SWEEP_ASK_GATE_MARKER = "ASK-GATE:"

# Canonical phase -> the ``Ticket`` FSM transition method that records it.
_CANONICAL_TO_TRANSITION: dict[str, str] = {
    "planning": "plan",
    "scoping": "scope",
    "coding": "code",
    "testing": "test",
    "reviewing": "review",
    "shipping": "ship",
    "retro": "retrospect",
    "requesting_review": "request_review",
}


#: The ``raise_card``-dispatched composer: shell-denied, like
#: ``scanning_news``/``triage_assessing``, so it shares their ``MAINTENANCE``
#: cost class. Dispatched directly by ``raise_card``, not a loop scanner, so
#: it is registered in ``SUBAGENT_BY_PHASE`` only, not ``SCANNER_DISPATCHED_PHASES``.
ESCALATION_COMPOSING_PHASE: str = "escalation_composing"

#: The read-only check of a ticket before a card asks to start or carry on its work; minted on demand by
#: ``teatree.core.intake.ticket_assessment``, shell-denied like the composer.
TICKET_ASSESSING_PHASE: str = "ticket_assessing"

#: The phases that only serve an owner card about a ticket, so no start, wait, park or wanted gate holds them.
CARD_SERVING_PHASES: frozenset[str] = frozenset({ESCALATION_COMPOSING_PHASE, TICKET_ASSESSING_PHASE})

#: The phase that runs a ticket's e2e spec and posts its evidence on the open merge request.
E2E_PHASE: str = "e2e"
MERGE_FIX_ROUND_MARKER = "[merge-rework]"


def merge_fix_round_key(head: str) -> str:
    """How the merge gates' fix round of *head* names itself in its task's reason."""
    return f"{MERGE_FIX_ROUND_MARKER} {head}"


#: The phase of the merge-quality critic a merge waits on.
CRITIC_PHASE: str = "critic_reviewing"

#: The single source of truth mapping a ticket ``(role, phase)`` pair to the
#: sub-agent the loop dispatches for it. Every author phase routes to its OWN
#: phase agent: the headless executor invokes it when a phase task is claimed
#: (BLUEPRINT §5.2 / §17.8 invariant 10). Keyed on the canonical phase token so
#: a task stored with any accepted spelling resolves through ``normalize_phase``.
SUBAGENT_BY_PHASE: dict[tuple[str, str], str] = {
    ("author", "planning"): "t3:planner",
    ("reviewer", "reviewing"): "t3:reviewer",
    ("author", "coding"): "t3:coder",
    ("author", "testing"): "t3:tester",
    ("author", "reviewing"): "t3:reviewer",
    ("author", "shipping"): "t3:shipper",
    ("author", "requesting_review"): "t3:review-request",
    ("author", "answering"): "t3:answerer",
    ("author", "coordinating"): "t3:coordinator",
    # raise_card's composer: reads an EscalationRequest's structured facts and
    # hands back composed question/why text; shell-denied like the answerer.
    ("author", ESCALATION_COMPOSING_PHASE): "t3:escalation-composer",
    ("author", TICKET_ASSESSING_PHASE): "t3:ticket-assessor",
    ("author", SCANNING_NEWS_PHASE): "t3:scanning-news",
    # Orthogonal reactive phase (like ``scanning_news``): no FSM transition, so not
    # in ``_PHASE_ALIASES``/``CANONICAL_PHASES``. The shell-denied triage assessor
    # judges each OPEN needs-triage issue and RETURNS a typed
    # ``triage_recommendations`` envelope the recorder persists behind the ask-gate;
    # it never acts. Enters ``AGENT_ZONES`` via ``SUBAGENT_BY_PHASE.values()`` and is
    # therefore auto in ``PERSISTED_AT_SOURCE_ZONES`` — there is no autonomous act path.
    ("author", "triage_assessing"): "t3:triage-assessor",
    ("author", "e2e"): "t3:e2e",
    ("reviewer", "e2e_reviewing"): "t3:e2e-review",
    ("author", "e2e_reviewing"): "t3:e2e-review",
    # Orthogonal reactive phase (like ``answering``/``scanning_news``): no FSM
    # transition, so not in ``_PHASE_ALIASES``/``CANONICAL_PHASES``. Registered
    # here so it is dispatchable and carries the find-then-verify fan-out below.
    ("author", "bughunt"): "t3:bughunter",
    # Red-MR auto-fix: the loop persistence handler for a failing
    # ``my_pr.failed`` PR creates an author ``debugging`` task the /loop slot
    # dispatches to the ``debugger`` sub-agent. ``debug`` is the AGENT_BY_KIND
    # dispatch *zone*; ``debugging`` is the phase this row runs under.
    ("author", "debugging"): "t3:debugger",
    # The async user-proxy critic runs as its OWN phase so its
    # result (which returns ONLY ``critic_verdict``) is measured against the critic
    # evidence contract, not the reviewing one — a critic result would otherwise fail
    # ``check_evidence("reviewing")`` (which wants ``decisions``/``review_verdict``)
    # before ``record_returned_critic_verdict`` is reached. Reuses the ``t3:reviewer``
    # read-only+web sub-agent; the per-task critic contract drives the ``critic_verdict``
    # it returns. The dispatch runs on the delivered (author-role) ticket.
    ("author", "critic_reviewing"): "t3:reviewer",
    # The directive interpreter: a headless read-only pass that turns a
    # plain-language directive into a typed ``MechanismSketch``, running as its OWN
    # phase so its result (which returns ONLY ``directive_interpretation``) is measured
    # against the interpret evidence contract, not the planning one. Reuses the
    # ``t3:planner`` read-only+codebase-search sub-agent — the interpreter must find
    # the REAL core seam every overlay flows through. The per-task interpreter contract
    # (the mechanism-design doctrine and one worked example) drives the sketch it returns.
    ("author", DIRECTIVE_INTERPRETING_PHASE): "t3:planner",
    # An owner ask's worker until an admin has confirmed the factory's reading of it: read-only, no FSM transition,
    # so not in ``CANONICAL_PHASES``; its one output is ``asks restate`` (``ops/models/owner_ask_confirmation.py``).
    ("author", "restating"): "t3:planner",
}

#: The sub-agents that AUTHOR source. The read-only and coordinating ones (``t3:reviewer``,
#: ``t3:planner``, ``t3:shipper``) are excluded: gating them would refuse the work that records a plan.
IMPLEMENTING_SUBAGENTS: frozenset[str] = frozenset({"t3:coder", "t3:debugger", "t3:tester", "t3:e2e"})

SUBAGENT_BY_IMPLEMENTING_PHASE: dict[str, str] = {
    phase: subagent for (_role, phase), subagent in SUBAGENT_BY_PHASE.items() if subagent in IMPLEMENTING_SUBAGENTS
}

IMPLEMENTING_PHASES: frozenset[str] = frozenset(SUBAGENT_BY_IMPLEMENTING_PHASE)

#: The phases whose run writes the ticket's checkout.
CHECKOUT_PHASES: frozenset[str] = frozenset({"coding", "testing", "debugging"})
#: The phases whose run ends in a push to the forge.
PUSHING_PHASES: frozenset[str] = frozenset({"coding", "debugging", "shipping"})

#: Phases a loop SCANNER writes DIRECTLY to ``Task.phase``, bypassing the
#: ``SUBAGENT_BY_PHASE`` ``(role, phase)`` dispatch map.
#: They are still dispatchable ``Task`` rows, so the phase-tools totality
#: lane (``tests/conformance/test_registry_parity.py``) must treat them as producers
#: that REQUIRE an explicit ``_TOOLS_BY_PHASE`` least-privilege entry — the read-only
#: fallback must never be the silent resolution for one. Owned HERE, in the
#: canonical phase vocabulary, so a scanner and the totality lane read ONE source of
#: truth rather than two literals that can drift; each scanner module re-exports its
#: own token from this set.
SHORT_DESCRIBE_PHASE: str = "short_describe"
SCANNER_DISPATCHED_PHASES: frozenset[str] = frozenset(
    {
        ARCHITECTURAL_REVIEW_PHASE,
        DOGFOOD_SMOKE_PHASE,
        DOCS_REFRESH_PHASE,
        BACKLOG_SWEEP_PHASE,
        EVALS_PHASE,
        SHORT_DESCRIBE_PHASE,
    }
)

#: Every canonical FSM phase plus every reactive/dispatch-only phase registered
#: in ``SUBAGENT_BY_PHASE`` (``debugging``/``bughunt``/``answering``/…) and every
#: scanner-dispatched phase (``SCANNER_DISPATCHED_PHASES``). The full set a phase-keyed
#: config key (``OverlayConfig.stage_skills``, ``OverlayConfig.factory_phase_harness_candidates``)
#: may name — a key that does not normalize into this set is a typo the field validator rejects.
KNOWN_PHASES: frozenset[str] = (
    CANONICAL_PHASES | frozenset(phase for _role, phase in SUBAGENT_BY_PHASE) | SCANNER_DISPATCHED_PHASES
)


class PhaseCost(StrEnum):
    """Whether a phase's agent mutates source, and how bounded its turn count is.

    ONE verdict for the whole headless queue would refuse a short review task on the
    same brake as a long coding agent, and starve the phases that RETIRE work (a merged
    PR frees a worktree and its agent), so the brake would hold itself on. CHEAP is a
    comparison, not an absolute: a cheap agent still gets a shell and can still run a
    suite. It names the class worth admitting a FEW of through a brake, which is why it
    is paired with a ceiling rather than an exemption.
    """

    CHEAP = "cheap"
    EXPENSIVE = "expensive"
    ANSWERING = "answering"
    ARCHITECTURAL_REVIEW = "architectural_review"
    MAINTENANCE = "maintenance"


MAINTENANCE_PHASES = (PERIODIC_LOOP_PHASES - {ARCHITECTURAL_REVIEW_PHASE}) | CARD_SERVING_PHASES

#: Maintenance phases no periodic loop schedules because one named function mints their Task on demand:
#: ``phase -> "module:function"``. This is the only place a phase is declared on-demand. The parity conformance
#: test requires every maintenance phase to be declared by exactly one periodic loop OR to be listed here, and
#: every entry here to name a function that really creates that phase's Task, is called, and has no loop.
ON_DEMAND_PHASE_CREATORS: Mapping[str, str] = MappingProxyType(
    {
        ESCALATION_COMPOSING_PHASE: "teatree.core.escalation.raise_card:_dispatch",
        TICKET_ASSESSING_PHASE: "teatree.core.intake.ticket_assessment:_dispatch",
    }
)

#: Periodic tasks and the phases staged by automation before claiming a shared place.
LOOP_LANE_PHASES: frozenset[str] = PERIODIC_LOOP_PHASES | CARD_SERVING_PHASES

#: A pending periodic loop task unseated this long is retired as superseded; its loop queues a fresh run.
LOOP_TASK_FRESHNESS = timedelta(hours=24)


#: Review and work-retiring phases have separate bounds outside the coding ceiling.
#: Periodic maintenance has its own bounded lane; other background work stays with coding.
#: Cheap is not free: ``_TOOLS_BY_PHASE`` grants these phases ``shell``, the
#: cold-review procedure provisions a detached review checkout, a
#: reviewer is told to run the suite, and a ``shipping`` agent's push fires the parity
#: hook — so one of these agents can load the box. What separates them is that their
#: work CONVERGES: a review ends at a verdict, a ship ends at a merged PR that frees a
#: worktree and its agent, where a coding agent's turn count is open-ended. Because
#: cheap still costs, each exemption has a small CEILING rather than a free pass — the
#: bound is what makes the class safe, not the cost of one member. Membership is
#: deliberately harness-owned (beside :data:`SUBAGENT_BY_PHASE`) and NOT
#: operator-configurable: a per-deployment override could move ``coding`` into the
#: exempt lane, which is the unbounded-lane failure this exemption must never become.
#: Verdict producers unblock work waiting for review.
#: Opening or merging a PR frees the worktree and agent, so these must retain a seat under load.
RETIRING_PHASES: frozenset[str] = frozenset({"shipping", "requesting_review"})
CHEAP_PHASES: frozenset[str] = REVIEW_PHASES | RETIRING_PHASES
#: An owner's Slack question is a short read-only run (median 12.5 turns, p90 27 s): its own bounded class, apart
#: from the coding ceiling and from the review and retiring seats. Harness-owned, not operator-configurable.
COORDINATING_PHASE = "coordinating"
ANSWERING_PHASES: frozenset[str] = frozenset({"answering", COORDINATING_PHASE})


def is_coordinating(phase: str) -> bool:
    """Whether *phase* runs the owner's own Slack message (the only phase with its own seat and executor)."""
    return normalize_phase(phase) == COORDINATING_PHASE


class CheapClass(StrEnum):
    REVIEW = "review"
    RETIRING = "retiring"

    @classmethod
    def of(cls, phase: str) -> "CheapClass | None":
        canonical = normalize_phase(phase)
        if canonical in REVIEW_PHASES:
            return cls.REVIEW
        if canonical in RETIRING_PHASES:
            return cls.RETIRING
        return None

    def spellings(self) -> frozenset[str]:
        return phase_set_spellings(REVIEW_PHASES if self is CheapClass.REVIEW else RETIRING_PHASES)


#: The lanes that partition every phase: a stored phase falls in exactly one, and an unregistered one in expensive.
ADMISSION_LANES: tuple[PhaseCost | CheapClass, ...] = (
    PhaseCost.EXPENSIVE,
    CheapClass.REVIEW,
    CheapClass.RETIRING,
    PhaseCost.ANSWERING,
    PhaseCost.ARCHITECTURAL_REVIEW,
    PhaseCost.MAINTENANCE,
)


def phase_cost(phase: str) -> PhaseCost:
    """Classify *phase* for admission. Anything unrecognised is EXPENSIVE.

    Fail-safe by construction: only explicitly registered cheap, answering,
    architectural-review, or maintenance phases leave the coding class, so a new or
    misspelled phase inherits the coding bound rather than an exemption. ``phase`` is
    normalized, so a row stored under a short verb (``review``) classifies like its
    canonical gerund.
    """
    canonical = normalize_phase(phase)
    if canonical in ANSWERING_PHASES:
        return PhaseCost.ANSWERING
    if canonical == ARCHITECTURAL_REVIEW_PHASE:
        return PhaseCost.ARCHITECTURAL_REVIEW
    if canonical in MAINTENANCE_PHASES:
        return PhaseCost.MAINTENANCE
    return PhaseCost.CHEAP if canonical in CHEAP_PHASES else PhaseCost.EXPENSIVE


def phase_set_spellings(phases: Iterable[str]) -> frozenset[str]:
    """Every stored spelling of every phase in *phases*, so ``phase__in=...`` matches a row however it was written."""
    return frozenset(spelling for phase in phases for spelling in phase_spellings(phase))


def cheap_phase_spellings() -> frozenset[str]:
    """Every stored spelling of every cheap phase — the DB-side of :func:`phase_cost`.

    Lets ``phase__in=...`` count the live cheap lane without a per-row normalize call,
    matching a row whichever accepted spelling it was written with.
    """
    return phase_set_spellings(CHEAP_PHASES)


def subagent_for_phase(role: str, phase: str) -> str:
    """Return the sub-agent for a ticket ``(role, phase)`` pair, or ``""``.

    ``phase`` is normalized so a task stored with a short-verb spelling
    (``code``/``test``/``review``/``ship``) resolves the same as the
    canonical gerund. An empty string means the pair has no registered
    sub-agent (operator triage) — the single authority both the loop
    dispatcher and the ``loop_dispatch`` command consult.
    """
    return SUBAGENT_BY_PHASE.get((role, normalize_phase(phase)), "")


#: The inclusive ``(min, max)`` bound on a fan-out's ``N`` (concurrent verifiers
#: / judges). ``2`` is the floor (a single agent is not a fan-out); ``5`` is the
#: ceiling for a registered panel. Conformance checks every registry entry.
_FANOUT_N_BOUNDS: tuple[int, int] = (2, 5)


@dataclass(frozen=True)
class PhaseFanout:
    """The teatree-owned fan-out spec for one ``(role, phase)`` pair.

    *   ``pattern`` — the named dynamic-workflow shape (``adversarial-verify``,
        ``judge-panel``) the registered phase performs. Version-controlled prose,
        not a runtime-loaded script: the directive degrades to inline
        sequential rigor when no formal workflow runtime engages.
    *   ``fanout_n`` — the default panel width (concurrent verifiers / judges).
        Within :data:`_FANOUT_N_BOUNDS`.
    *   ``directive_template`` — the plain-prompt instruction rendered into the
        sub-agent's prompt. ``{n}`` is substituted with the registered width. The
        text is SDK/API-portable (BLUEPRINT §2): identical whether the flow is
        driven by the terminal today or the Agent SDK later.
    """

    pattern: str
    fanout_n: int
    directive_template: str


#: The fan-out registry, parallel to
#: ``SUBAGENT_BY_PHASE``. CONFORMANCE: every key here MUST also be a
#: ``SUBAGENT_BY_PHASE`` key (a fan-out can only apply to a dispatched
#: ``(role, phase)`` pair). Keyed on the canonical phase token so a task stored
#: with any accepted spelling resolves through ``normalize_phase``.
#:
#: review → adversarial-verify (one verifier per finding, default 3); planning
#: → judge-panel (N independent plans + a synthesis pass, default 3). Both the
#: author-role and reviewer-role reviewing phases carry the adversarial-verify
#: directive (a self-authored review and an assigned cold review both benefit).
#: bughunt → find-then-verify (N independent bug-finding passes, then a
#: verification pass that reproduces each candidate before it is reported).
FANOUT_BY_PHASE: dict[tuple[str, str], PhaseFanout] = {
    ("reviewer", "reviewing"): PhaseFanout(
        pattern="adversarial-verify",
        fanout_n=3,
        directive_template=(
            "FAN-OUT (adversarial-verify, N={n}): treat this review as an "
            "adversarial-verification panel of {n}. For each substantive "
            "finding, run an independent verification pass that actively tries "
            "to disprove it before you report it, so a false positive is caught "
            "by a sibling pass rather than shipped. If a parallel workflow "
            "runtime is available use it; otherwise perform the {n} passes "
            "inline and sequentially."
        ),
    ),
    ("author", "reviewing"): PhaseFanout(
        pattern="adversarial-verify",
        fanout_n=3,
        directive_template=(
            "FAN-OUT (adversarial-verify, N={n}): treat this review as an "
            "adversarial-verification panel of {n}. For each substantive "
            "finding, run an independent verification pass that actively tries "
            "to disprove it before you report it, so a false positive is caught "
            "by a sibling pass rather than shipped. If a parallel workflow "
            "runtime is available use it; otherwise perform the {n} passes "
            "inline and sequentially."
        ),
    ),
    ("author", "planning"): PhaseFanout(
        pattern="judge-panel",
        fanout_n=3,
        directive_template=(
            "FAN-OUT (judge-panel, N={n}): draft {n} independent candidate "
            "plans for this work, each exploring a distinct approach, then run "
            "a synthesis pass that judges them against one another and produces "
            "the single best plan (taking the strongest elements of each). If a "
            "parallel workflow runtime is available use it; otherwise produce "
            "the {n} candidates and the synthesis inline and sequentially."
        ),
    ),
    ("author", "bughunt"): PhaseFanout(
        pattern="find-then-verify",
        fanout_n=3,
        directive_template=(
            "FAN-OUT (find-then-verify, N={n}): run {n} independent bug-finding "
            "passes over the target, each hunting a distinct class of defect "
            "(logic errors, unhandled edge cases, races, stale assumptions). "
            "Then run a verification pass that reproduces each candidate before "
            "reporting it, so a false positive is caught by the verify pass "
            "rather than shipped. If a parallel workflow runtime is available "
            "use it; otherwise perform the {n} find passes and the verification "
            "inline and sequentially."
        ),
    ),
}


def fanout_for_phase(role: str, phase: str) -> "PhaseFanout | None":
    """Return the :class:`PhaseFanout` for a ``(role, phase)`` pair, or ``None``.

    ``phase`` is normalized so a task stored with a short-verb spelling
    (``review``/``plan``) resolves the same as the canonical gerund. ``None``
    means the pair has no registered fan-out — the single authority both
    dispatch routes consult. Mirrors :func:`subagent_for_phase`.
    """
    return FANOUT_BY_PHASE.get((role, normalize_phase(phase)))


def resolve_fanout_directive(role: str, phase: str) -> str:
    """Render the registered fan-out directive for a ``(role, phase)`` pair.

    The SINGLE chokepoint both the interactive (``loop_dispatch._task_to_dict``)
    and headless (``agents.prompt.build_system_context``) routes call. A pair
    absent from :data:`FANOUT_BY_PHASE` renders the empty string.
    """
    spec = fanout_for_phase(role, phase)
    if spec is None:
        return ""
    return spec.directive_template.format(n=spec.fanout_n)


def canonicalize_phase_keys(value: dict[str, list[str]]) -> dict[str, list[str]]:
    """Canonicalize a phase-keyed map of names, rejecting an unknown phase.

    Each key normalizes to its canonical phase (so a stored alias ``review`` and
    a lookup gerund ``reviewing`` resolve to one entry); a key that does not
    normalize into :data:`KNOWN_PHASES` is a typo and raises (fail loud at config
    load). Empty names are dropped.
    """
    canonical: dict[str, list[str]] = {}
    for phase, names in value.items():
        key = normalize_phase(phase)
        if key not in KNOWN_PHASES:
            msg = f"phase key {phase!r} is not a known phase (normalized {key!r})"
            raise ValueError(msg)
        canonical[key] = [name for name in names if isinstance(name, str) and name]
    return canonical


def phase_transition(phase: str) -> str | None:
    """Return the FSM transition method name for ``phase``, or ``None``.

    ``None`` means the phase has no associated FSM transition (e.g. a
    free-form phase), so callers must not attempt to advance the FSM.
    """
    return _CANONICAL_TO_TRANSITION.get(normalize_phase(phase))
