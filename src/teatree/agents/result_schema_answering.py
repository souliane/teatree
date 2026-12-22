"""The envelope fields a shell-denied answering agent hands back: its reply, its work item, its proposed actions.

Split out of the over-cap ``result_schema.py`` (docs/module-health.md), not for a concern of its own.
"""

from enum import StrEnum
from typing import TypedDict

from teatree.core.modelkit.coordinator_action import ACTION_SPECS

type JSONSchema = dict[str, object]


class ReadingKind(StrEnum):
    ONE_OFF = "one_off"
    STANDING_RULE = "standing_rule"
    QUESTION = "question"
    BATCH = "batch"
    UNCLEAR = "unclear"


class AnswerReading(TypedDict, total=False):
    """How the coordinator read the owner's message; stored in the attempt result and nowhere else."""

    kind: str
    horizon: str
    why: str
    sure: bool
    overrules: bool


class AnswerEnvelope(TypedDict, total=False):
    """A shell-denied answering agent's drafted reply, handed back for approval."""

    text: str
    no_reply: str
    thread_ref: str
    reading: AnswerReading


class OpenItem(TypedDict, total=False):
    """One promise still open, with the id of the row that carries it."""

    what: str
    id: str


class EscalationCardEnvelope(TypedDict, total=False):
    """A shell-denied ``escalation_composing`` agent's composed owner-card text.

    Only the question and the why sentence — the decision, checked facts, blocker,
    options and subject are already fixed by the situation (``raise_card``'s
    caller-supplied ``EscalationFacts``), so the model never widens them.
    """

    question: str
    why: str


class TicketAssessmentEnvelope(TypedDict, total=False):
    """A shell-denied ``ticket_assessing`` agent's check of one ticket: a verdict, then the four answers a card shows.

    The answers are still needed, already done, missing and waiting on others, then what it could not check.
    """

    verdict: str
    target: str
    reason: str
    still_needed: str
    done: list[str]
    missing: list[str]
    blockers: list[str]
    could_not_check: list[str]
    evidence: list[str]


class WorkItemEnvelope(TypedDict, total=False):
    """What a shell-denied answering agent decided the owner's request BECOMES.

    Exactly one of the three shapes: attach to ``existing_issue_url`` (reuse before
    file), file ``title``/``body``, or declare ``no_work_reason``. An absent channel on
    a work-implying request is the silent drop the phase gate refuses.
    """

    title: str
    body: str
    existing_issue_url: str
    no_work_reason: str


class CoordinatorActionRequest(TypedDict, total=False):
    """One action the coordinator proposes; code checks it against the closed table and the owner's limits."""

    kind: str
    ticket: str
    card: str
    task: str
    text: str
    reply: str
    rule: str


ANSWER_SCHEMA_PROPERTY: JSONSchema = {
    "type": "object",
    "description": "A shell-denied answering agent's drafted reply, handed back for approval-gated posting.",
    "properties": {
        "text": {"type": "string"},
        "no_reply": {
            "type": "string",
            "description": "Instead of `text`, when you have nothing useful to add: one line saying why.",
        },
        "thread_ref": {"type": "string"},
        "reading": {
            "type": "object",
            "description": (
                "How you read the admin's message. Unclear or not sure: ask one question and propose no action."
            ),
            "properties": {
                "kind": {"enum": [kind.value for kind in ReadingKind]},
                "horizon": {"enum": ["now", "until_event", "always"]},
                "why": {"type": "string"},
                "sure": {"type": "boolean"},
                "overrules": {
                    "type": "boolean",
                    "description": "True when the admin's message re-reads your reading of an earlier one.",
                },
            },
            "required": ["kind", "sure"],
        },
    },
}

OPEN_ITEMS_SCHEMA_PROPERTY: JSONSchema = {
    "type": "array",
    "description": (
        "Each promise still open: what, and the id of the ticket, task or card that carries it. "
        "An entry with no id is filed on the session's working list and given one."
    ),
    "items": {
        "type": "object",
        "properties": {"what": {"type": "string"}, "id": {"type": ["string", "integer"]}},
        "required": ["what"],
    },
}

ESCALATION_CARD_SCHEMA_PROPERTY: JSONSchema = {
    "type": "object",
    "description": (
        "A shell-denied escalation-composing agent's composed owner-card question and why sentence, "
        "handed back for server-side recording as a DeferredQuestion."
    ),
    "properties": {
        "question": {"type": "string"},
        "why": {"type": "string"},
    },
    "required": ["question", "why"],
}

_TEXTS: JSONSchema = {"type": "array", "items": {"type": "string"}}

TICKET_ASSESSMENT_SCHEMA_PROPERTY: JSONSchema = {
    "type": "object",
    "description": (
        "A shell-denied ticket-assessing agent's check of one ticket before a card asks to start or carry on its "
        "work, handed back for server-side recording on the ticket."
    ),
    "properties": {
        "verdict": {"type": "string"},
        "target": {"type": "string"},
        "reason": {"type": "string"},
        "still_needed": {"type": "string"},
        "done": _TEXTS,
        "missing": _TEXTS,
        "blockers": _TEXTS,
        "could_not_check": _TEXTS,
        "evidence": _TEXTS,
    },
    "required": ["verdict", "still_needed", "done", "missing", "blockers"],
}

WORK_ITEM_SCHEMA_PROPERTY: JSONSchema = {
    "type": "object",
    "description": (
        "What the owner's request becomes: an existing issue to attach to, a new issue to file, "
        "or a stated reason no work is needed."
    ),
    "properties": {
        "title": {"type": "string"},
        "body": {"type": "string"},
        "existing_issue_url": {"type": "string"},
        "no_work_reason": {"type": "string"},
    },
}

ACTIONS_SCHEMA_PROPERTY: JSONSchema = {
    "type": "array",
    "description": (
        "Actions the coordinator proposes beyond its reply. Code runs only the kinds of the closed action "
        "table, each checked against the owner's limits; anything else is refused and runs nothing."
    ),
    "items": {
        "type": "object",
        "properties": {
            name: {"type": "string"}
            for name in ("kind", *sorted({argument for spec in ACTION_SPECS.values() for argument in spec.arguments}))
        },
        "required": ["kind"],
    },
}
