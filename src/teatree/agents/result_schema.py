"""Structured result schema and phase evidence requirements for agent tasks."""

from collections.abc import Callable
from typing import NotRequired, TypedDict

from teatree.agents.result_payloads import (
    answer_text,
    interpretation_carries_payload,
    no_reply_reason,
    recommendation_persists,
    source_read_url,
    verdict_carries_payload,
)
from teatree.agents.result_schema_answering import (
    ACTIONS_SCHEMA_PROPERTY,
    ANSWER_SCHEMA_PROPERTY,
    ESCALATION_CARD_SCHEMA_PROPERTY,
    OPEN_ITEMS_SCHEMA_PROPERTY,
    TICKET_ASSESSMENT_SCHEMA_PROPERTY,
    WORK_ITEM_SCHEMA_PROPERTY,
    AnswerEnvelope,
    CoordinatorActionRequest,
    EscalationCardEnvelope,
    OpenItem,
    TicketAssessmentEnvelope,
    WorkItemEnvelope,
)
from teatree.agents.result_schema_critic import CRITIC_VERDICT_SCHEMA_PROPERTY
from teatree.agents.result_schema_owner_stop import OWNER_STOP_SCHEMA_PROPERTIES, OwnerStop
from teatree.agents.result_schema_restating import RESTATED_FACTS_KEY, RESTATED_FACTS_SCHEMA_PROPERTY, RestatedFacts
from teatree.agents.result_schema_review import (
    REVIEW_HEAD_MISMATCH_SCHEMA_PROPERTY,
    REVIEW_VENUE_LIMIT_SCHEMA_PROPERTY,
    REVIEW_VERDICT_SCHEMA_PROPERTY,
    ReviewFinding,
    ReviewHeadMismatch,
    ReviewVenueLimit,
    ReviewVerdictEnvelope,
)
from teatree.agents.result_schema_ticket_sweep import TICKET_SWEEP_SCHEMA_PROPERTY, TicketSweepEvidence
from teatree.core.modelkit.phase_tools import ENVELOPE_VERDICT_PHASES
from teatree.core.modelkit.phases import normalize_phase
from teatree.core.models.check_first import CHECKED_FINDINGS_KEY, CHECKED_FINDINGS_SCHEMA_PROPERTY
from teatree.core.models.fix_record_types import ALREADY_FIXED_SHAPE, FIX_RECORD_FIELDS, FixRecord, already_fixed_claim
from teatree.core.models.mechanism_sketch import MechanismSketchDict
from teatree.core.models.types import PlanAdequacy


class FileChange(TypedDict, total=False):
    path: str
    action: str  # "created", "modified", "deleted"
    lines_added: int
    lines_removed: int


class SingleTestResult(TypedDict, total=False):
    name: str
    command: str
    passed: bool
    merge_base_passed: bool
    duration_seconds: float
    error: str


class CheckoutHead(TypedDict):
    path: str
    head: str
    merge_base: NotRequired[str]


class SkillApplication(TypedDict):
    skill: str
    evidence: str


class ArticleSuggestion(TypedDict, total=False):
    """One news-scan candidate a shell-denied scanning_news agent hands back."""

    title: str
    url: str
    rationale: str
    action: str
    decision_reason: str
    backlog_checked: bool
    base_red: bool
    duplicate_of: str
    ticket_title: str
    ticket_body: str


class SourceRead(TypedDict):
    """Whether a shell-denied scanning_news agent read one SOURCES line's page."""

    url: str
    read: bool


class TriageRecommendation(TypedDict, total=False):
    """One assessed ``needs-triage`` issue a shell-denied triage_assessing agent hands back."""

    issue_url: str
    verdict: str
    suggested_labels: list[str]
    priority: str
    duplicate_of: str
    rationale: str


class ReviewContextEnvelope(TypedDict, total=False):
    work_item: str
    documents: list[str]
    analysis: str


class AntiVacuityEnvelope(TypedDict, total=False):
    ac_coverage: str
    proven_tests: list[str]
    no_new_tests: bool


class IntegrationReviewEnvelope(TypedDict, total=False):
    repos: list[str]


class CriticItemVerdictDict(TypedDict, total=False):
    slug: str
    status: str
    citation: str
    verified: bool
    points: list[ReviewFinding]
    resolutions: list[dict[str, str]]


class CriticVerdictEnvelope(TypedDict, total=False):
    """The autonomous user-proxy critic's typed verdict, recorded server-side."""

    grader_identity: str
    items: list[CriticItemVerdictDict]


class DirectiveInterpretationEnvelope(TypedDict, total=False):
    """A directive interpreter's typed return, recorded server-side."""

    interpreter_identity: str
    constraint_statement: str
    sketch: MechanismSketchDict
    clarifying_questions: list[str]


class AgentResult(OwnerStop, total=False):
    """Structured result from an agent task execution."""

    summary: str
    plan_text: str
    repos: list[str]
    base_sha: str
    adequacy: PlanAdequacy
    files_modified: list[FileChange]
    tests_run: list[SingleTestResult]
    tests_passed: int
    tests_failed: int
    tested_heads: list[CheckoutHead]
    decisions: list[str]
    operator_inputs: list[str]
    review_verdict: ReviewVerdictEnvelope
    review_head_mismatch: ReviewHeadMismatch
    review_venue_limit: ReviewVenueLimit
    review_context: ReviewContextEnvelope
    anti_vacuity: AntiVacuityEnvelope
    integration_review: IntegrationReviewEnvelope
    critic_verdict: "CriticVerdictEnvelope"
    directive_interpretation: "DirectiveInterpretationEnvelope"
    article_suggestions: list[ArticleSuggestion]
    source_reads: list[SourceRead]
    triage_recommendations: list[TriageRecommendation]
    answer: AnswerEnvelope
    escalation_card: EscalationCardEnvelope
    ticket_assessment: TicketAssessmentEnvelope
    work_item: WorkItemEnvelope
    actions: list[CoordinatorActionRequest]
    open_items: list[OpenItem]
    fix_record: FixRecord
    checked_findings: list[dict[str, str]]
    ticket_sweep: TicketSweepEvidence
    restated_facts: RestatedFacts
    next_steps: list[str]
    notes_for_next_phase: list[str]
    commands_executed: list[str]
    skill_application: list[SkillApplication]


type JSONSchema = dict[str, object]

MAX_NOTES_FOR_NEXT_PHASE = 5
NOTES_FOR_NEXT_PHASE_PURPOSE = (
    "Facts you verified and traps you hit that the next phase on this ticket will need "
    "and that the code, the ticket and the diff do not already show."
)

#: One :class:`~teatree.core.models.types.AdequacySection` — substantive ``content``
#: (free text, or a list of items for ``integration_seams``/``edge_cases``) OR an
#: explicit reasoned ``none_reason`` negative. Shared by all five required sections
#: of the ``adequacy`` manifest so the schema cannot drift section-to-section.
_ADEQUACY_SECTION_SCHEMA: JSONSchema = {
    "type": "object",
    "properties": {
        "content": {"type": ["string", "array"], "items": {"type": "string"}},
        "none_reason": {"type": "string"},
    },
}

RESULT_JSON_SCHEMA: JSONSchema = {
    "type": "object",
    "properties": {
        "summary": {"type": "string", "description": "One-line summary of what the agent did."},
        "skill_application": {
            "type": "array",
            "description": "One honest reference per required skill; self-report, not verified compliance.",
            "items": {
                "type": "object",
                "properties": {"skill": {"type": "string"}, "evidence": {"type": "string"}},
                "required": ["skill", "evidence"],
                "additionalProperties": False,
            },
        },
        "plan_text": {"type": "string", "description": "Full plan text produced by the planner agent."},
        "repos": {
            "type": "array",
            "items": {"type": "string"},
            "description": "The repositories the plan changes, by name, as the planner decided them.",
        },
        "base_sha": {
            "type": "string",
            "description": (
                "The 40-char hex target-branch HEAD the plan was authored against, recorded on the "
                "PlanArtifact so a plan bound to a stale base is detectable."
            ),
        },
        "adequacy": {
            "type": "object",
            "description": (
                "The plan's five-section adequacy manifest recorded on the PlanArtifact. "
                "Each section is substantive (`content`) OR carries an explicit reasoned negative "
                "(`none_reason`); silence never passes."
            ),
            "properties": {
                "design": _ADEQUACY_SECTION_SCHEMA,
                "integration_seams": _ADEQUACY_SECTION_SCHEMA,
                "edge_cases": _ADEQUACY_SECTION_SCHEMA,
                "test_strategy": _ADEQUACY_SECTION_SCHEMA,
                "acceptance_criteria": _ADEQUACY_SECTION_SCHEMA,
                "mechanism_placement": {
                    "type": "object",
                    "description": (
                        "A directive-linked ticket's extra section — the generic-shape decision checked "
                        "against the ratified MechanismSketch."
                    ),
                },
                "approved_debt": {
                    "type": "array",
                    "description": "Audited debt waivers the plan explicitly approves (pattern + reason).",
                    "items": {
                        "type": "object",
                        "properties": {
                            "pattern": {"type": "string"},
                            "reason": {"type": "string"},
                        },
                    },
                },
            },
        },
        "files_modified": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "action": {"type": "string", "enum": ["created", "modified", "deleted"]},
                    "lines_added": {"type": "integer"},
                    "lines_removed": {"type": "integer"},
                },
                "required": ["path", "action"],
            },
        },
        "tests_run": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "command": {"type": "string"},
                    "passed": {"type": "boolean"},
                    "merge_base_passed": {"type": "boolean"},
                    "duration_seconds": {"type": "number"},
                    "error": {"type": "string"},
                },
                "required": ["name", "passed"],
            },
        },
        "tests_passed": {"type": "integer"},
        "tests_failed": {"type": "integer"},
        "tested_heads": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "head": {"type": "string"},
                    "merge_base": {"type": "string"},
                },
                "required": ["path", "head"],
            },
            "description": (
                "Each tested checkout's path, its `git rev-parse HEAD` when the tests ran and, when a failing "
                "run was repeated there, the merge base with its target."
            ),
        },
        "decisions": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Design decisions the agent made during execution.",
        },
        "operator_inputs": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Accepted live operator directions recorded by the control path.",
        },
        "review_head_mismatch": REVIEW_HEAD_MISMATCH_SCHEMA_PROPERTY,
        "review_venue_limit": REVIEW_VENUE_LIMIT_SCHEMA_PROPERTY,
        "review_verdict": REVIEW_VERDICT_SCHEMA_PROPERTY,
        "review_context": {
            "type": "object",
            "properties": {
                "work_item": {"type": "string"},
                "documents": {"type": "array", "items": {"type": "string"}},
                "analysis": {"type": "string"},
            },
        },
        "anti_vacuity": {
            "type": "object",
            "properties": {
                "ac_coverage": {"type": "string"},
                "proven_tests": {"type": "array", "items": {"type": "string"}},
                "no_new_tests": {"type": "boolean"},
            },
        },
        "integration_review": {
            "type": "object",
            "properties": {"repos": {"type": "array", "items": {"type": "string"}}},
        },
        "critic_verdict": CRITIC_VERDICT_SCHEMA_PROPERTY,
        "directive_interpretation": {
            "type": "object",
            "description": "A directive interpreter's typed return, recorded server-side.",
            "properties": {
                "interpreter_identity": {"type": "string"},
                "constraint_statement": {"type": "string"},
                "sketch": {
                    "type": "object",
                    "properties": {
                        "kind": {"type": "string"},
                        "setting_key": {"type": "string"},
                        "setting_type": {"type": "string"},
                        "neutral_default": {},
                        "policy_chokepoint": {"type": "string"},
                        "activation_scope": {"type": "string"},
                        "activation_value": {},
                        "rejected_alternatives": {"type": "array", "items": {"type": "string"}},
                        "acceptance_tests": {"type": "array", "items": {"type": "string"}},
                        "refactors": {"type": "array", "items": {"type": "string"}},
                        "behavior_probe": {"type": "string"},
                        "probe_none_reason": {"type": "string"},
                    },
                },
                "clarifying_questions": {"type": "array", "items": {"type": "string"}},
            },
        },
        "article_suggestions": {
            "type": "array",
            "description": "Article decisions a shell-denied scanning_news agent hands back for settlement.",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "url": {"type": "string"},
                    "rationale": {"type": "string"},
                    "action": {"type": "string", "enum": ["file", "drop"]},
                    "decision_reason": {"type": "string"},
                    "backlog_checked": {"type": "boolean"},
                    "base_red": {"type": "boolean"},
                    "duplicate_of": {"type": "string"},
                    "ticket_title": {"type": "string"},
                    "ticket_body": {"type": "string"},
                },
                "required": ["url"],
            },
        },
        "source_reads": {
            "type": "array",
            "description": "One row per SOURCES line of a scanning_news task: its url and whether its page was read.",
            "items": {
                "type": "object",
                "properties": {"url": {"type": "string"}, "read": {"type": "boolean"}},
                "required": ["url", "read"],
            },
        },
        "triage_recommendations": {
            "type": "array",
            "description": "Assessed needs-triage issues a shell-denied assessor hands back for approval.",
            "items": {
                "type": "object",
                "properties": {
                    "issue_url": {"type": "string"},
                    "verdict": {"type": "string", "enum": ["keep", "close", "needs_info"]},
                    "suggested_labels": {"type": "array", "items": {"type": "string"}},
                    "priority": {"type": "string"},
                    "duplicate_of": {"type": "string"},
                    "rationale": {"type": "string"},
                },
                "required": ["issue_url", "verdict"],
            },
        },
        "answer": ANSWER_SCHEMA_PROPERTY,
        "escalation_card": ESCALATION_CARD_SCHEMA_PROPERTY,
        "ticket_assessment": TICKET_ASSESSMENT_SCHEMA_PROPERTY,
        "work_item": WORK_ITEM_SCHEMA_PROPERTY,
        "actions": ACTIONS_SCHEMA_PROPERTY,
        "open_items": OPEN_ITEMS_SCHEMA_PROPERTY,
        "fix_record": {
            "type": "object",
            "description": (
                "A fix-ticket's Definition-of-Done record, recorded server-side onto ticket.extra. "
                "Required on a kind=fix ticket — the DoD gate refuses DELIVERED without "
                "one — and ignored on any other. Omit the key entirely rather than returning a "
                "partial object: a partial record is refused, an absent one is a no-op. "
                "A branch that already holds "
                f"the fix ends with no commit by returning the claim alone: {ALREADY_FIXED_SHAPE}."
            ),
            "properties": {
                **{field: {"type": "string"} for field in FIX_RECORD_FIELDS},
                "already_fixed": {
                    "type": "object",
                    "properties": {"verified_head": {"type": "string"}, "evidence": {"type": "string"}},
                    "required": ["verified_head", "evidence"],
                },
            },
            "anyOf": [
                {"required": list(FIX_RECORD_FIELDS)},
                {"required": ["already_fixed"]},
            ],
        },
        CHECKED_FINDINGS_KEY: CHECKED_FINDINGS_SCHEMA_PROPERTY,
        "ticket_sweep": TICKET_SWEEP_SCHEMA_PROPERTY,
        RESTATED_FACTS_KEY: RESTATED_FACTS_SCHEMA_PROPERTY,
        **OWNER_STOP_SCHEMA_PROPERTIES,
        "next_steps": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Suggested follow-up actions.",
        },
        "notes_for_next_phase": {
            "type": "array",
            "items": {"type": "string"},
            "maxItems": MAX_NOTES_FOR_NEXT_PHASE,
            "description": f"At most {MAX_NOTES_FOR_NEXT_PHASE} short items: {NOTES_FOR_NEXT_PHASE_PURPOSE}",
        },
        "commands_executed": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Shell commands the agent ran.",
        },
    },
    "additionalProperties": False,
}


#: Per-phase required evidence fields. At least one
#: of these fields must be present AND non-empty in the agent's success
#: result, otherwise the phase recording is refused. Keys are canonical
#: phase tokens (``coding``/``testing``/``reviewing``/``shipping``/...).
#: Each value is the list of acceptable evidence fields — supplying ANY of
#: them satisfies the requirement (an "evidence is one of" check, not "all
#: of"). The minimum non-trivial assertion per phase: did the agent produce
#: something a human could verify after the fact?
#:
#: - ``coding``: at least one file change recorded.
#: - ``testing``: at least one test result OR a positive ``tests_passed``.
#: - ``reviewing``: a typed ``review_verdict`` returned for server-side recording,
#:   carrying a verdict the recorder can persist. A no-JSON run records an explicit
#:   head-bound unverified outcome instead. ``decisions`` does not satisfy this: a
#:   summary-plus-decisions result looks like a complete review and records no verdict.
#:   The verdict is the only artifact the merge gate consumes, so it is the only
#:   accepted evidence.
#: - ``shipping``: at least one command executed (``git push``, ``gh pr``...).
#: - ``scanning_news``: a ``source_reads`` row per source, read or not. A run that read none
#:   passes here and is failed by :mod:`teatree.agents.news_scan_recorder`, so the gate never
#:   asks an agent with nothing to report to invent article rows.
#: - ``answering``: an ``answer`` draft returned — same shell-denied hand-back;
#:   a summary-only run dropped the drafted reply.
#: - ``escalation_composing``: an ``escalation_card`` returned — same shell-denied
#:   hand-back; a summary-only run would leave the bound ``EscalationRequest`` owed.
#: - ``backlog_sweep``: Claude returns a ``ticket_sweep`` naming the run the sweep opened and
#:   closed. The metric the owner reads is "each sweep tends to zero
#:   changes", and a count the sweeping agent types into its own envelope measures
#:   nothing — a skipped sweep and a clean backlog both report ``0``. The run row is
#:   the measurement; :mod:`teatree.agents.ticket_sweep_recorder` checks the envelope
#:   against it.
#:
#: ``fix_record`` is deliberately ABSENT from this map: it is conditional on the
#: TICKET's kind, not the phase, so requiring it here would refuse every non-fix
#: coding run. Its absence is a no-op and only a malformed one is refused
#: (:mod:`teatree.agents.fix_record_recorder`).
#:
#: Phases not in this map carry no evidence requirement of their own.
#: ``scoping`` and ``retro`` are intentionally lightweight and may complete on
#: prose alone (:data:`PROSE_SUMMARY_ACCEPTED_PHASES`); every OTHER absent phase
#: — ``debugging``, ``bughunt``, ``e2e``, ``requesting_review``,
#: ``architectural_review``, ``dogfood_smoke``,
#: and any free-form phase — must still RETURN a result envelope, which
#: :meth:`ProseSummaryPolicy.allowed` enforces. Verdict reviews without one record
#: an unverified outcome at the dispatched head instead.
PHASE_REQUIRED_EVIDENCE: dict[str, tuple[str, ...]] = {
    "planning": ("plan_text",),
    "coding": ("files_modified",),
    "docs_refresh": ("files_modified", "commands_executed"),
    "testing": ("tests_run", "tests_passed"),
    **dict.fromkeys(sorted(ENVELOPE_VERDICT_PHASES), ("review_verdict",)),
    "critic_reviewing": ("critic_verdict",),
    "directive_interpreting": ("directive_interpretation",),
    "shipping": ("commands_executed",),
    "scanning_news": ("source_reads",),
    "triage_assessing": ("triage_recommendations",),
    "answering": ("answer",),
    "coordinating": ("answer",),
    "escalation_composing": ("escalation_card",),
    "ticket_assessing": ("ticket_assessment",),
    "backlog_sweep": ("ticket_sweep",),
}


#: Evidence a phase requires only when the TASK's own context demands it.
#: ``answering`` returns an ``answer`` on every run, but a run that was dispatched
#: because the owner's message implied WORK must also say what that work becomes —
#: otherwise the reply is posted, the request is dropped, and the two are
#: indistinguishable. The task-scoped predicate lives in
#: :mod:`teatree.core.answering.work_intent`; this map is what the brief and the
#: corrective re-dispatch instruction read, so both teach the same contract.
PHASE_CONDITIONAL_EVIDENCE: dict[str, tuple[str, ...]] = {
    "answering": ("work_item",),
}


def conditional_evidence_for_phase(phase: str) -> tuple[str, ...]:
    """Return the evidence fields *phase* can additionally require of a given task."""
    return PHASE_CONDITIONAL_EVIDENCE.get(normalize_phase(phase), ())


def required_evidence_for_phase(phase: str) -> tuple[str, ...]:
    """Return the accepted evidence fields for ``phase`` (empty if none required)."""
    return PHASE_REQUIRED_EVIDENCE.get(normalize_phase(phase), ())


#: Phases whose no-envelope run may still record the prose-only ``{"summary":
#: ...}`` fallback because the prose IS the deliverable — exactly the two the
#: :data:`PHASE_REQUIRED_EVIDENCE` block calls intentionally lightweight. Data,
#: not harness logic: widen this table — never the runner — to exempt a new phase.
PROSE_SUMMARY_ACCEPTED_PHASES: frozenset[str] = frozenset({"scoping", "retro"})


class ProseSummaryPolicy:
    """Phase predicates gating the envelope-less prose-only ``{"summary": ...}`` fallback."""

    @staticmethod
    def accepted(phase: str) -> bool:
        """Whether ``phase`` may record a prose summary when the agent emits no JSON envelope."""
        return normalize_phase(phase) in PROSE_SUMMARY_ACCEPTED_PHASES

    @staticmethod
    def allowed(phase: str) -> bool:
        """Whether ``_record_success`` may hand an envelope-less run on *phase* to the recorder."""
        return ProseSummaryPolicy.accepted(phase) or normalize_phase(phase) in PHASE_REQUIRED_EVIDENCE


type AgentResultBlob = dict[str, object]


#: Channels whose "evidence present" test is stricter than coarse truthiness:
#: the field must carry what the recorder actually PERSISTS (a url-bearing
#: suggestion, a text-bearing answer). Without this a schema-violating-but-
#: nonempty hand-back (``[{"title": "x"}]`` / ``{"thread_ref": "x"}``) the
#: recorder drops entirely would pass the gate and COMPLETE the task over zero
#: persisted work — the exact silent-drop class #9 closes.
_FIELD_PERSISTS: dict[str, Callable[[object], bool]] = {
    "source_reads": lambda v: isinstance(v, list) and any(source_read_url(item) for item in v),
    "triage_recommendations": lambda v: isinstance(v, list) and any(recommendation_persists(item) for item in v),
    "answer": lambda v: bool(answer_text(v) or no_reply_reason(v)),
    "escalation_card": lambda v: isinstance(v, dict) and bool(str(v.get("question") or "").strip()),
    "ticket_assessment": lambda v: isinstance(v, dict) and bool(v),
    "directive_interpretation": interpretation_carries_payload,
    "review_verdict": verdict_carries_payload,
}


def _field_carries_evidence(result: AgentResultBlob, field: str) -> bool:
    predicate = _FIELD_PERSISTS.get(field)
    if predicate is not None:
        return predicate(result.get(field))
    return bool(result.get(field))


def check_evidence(result: AgentResultBlob, phase: str) -> str:
    """Return an error message if *result* lacks required evidence, else ``""``."""
    if result.get("needs_user_input"):
        return ""
    accepted = required_evidence_for_phase(phase)
    if not accepted:
        return ""
    if any(_field_carries_evidence(result, field) for field in accepted):
        return ""
    if "files_modified" in accepted and all(already_fixed_claim(result.get("fix_record"))):
        return ""
    joined = " | ".join(accepted)
    return (
        f"missing required evidence for phase '{phase}': result must include one of [{joined}] with a non-empty value"
    )
