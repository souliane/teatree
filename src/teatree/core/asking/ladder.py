"""The one way a factory question reaches an admin: a card of an allowed kind, or the documented default."""

import enum
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TypedDict, Unpack

from teatree.core.asking.defaults import FALLBACK, Default
from teatree.core.factory.report import ReportKind, report
from teatree.core.modelkit.question_card import QuestionCard
from teatree.core.models.deferred_question import DeferredQuestion, DeferredQuestionError
from teatree.core.models.session import Session
from teatree.core.models.task import Task
from teatree.types import card_kind

LADDER_RESOLVER = "ladder"
LADDER_STAMP = "ladder"
MARKER_BELONGS_TO_AN_ADMIN = "that marker belongs to an admin question"


class Outcome(enum.StrEnum):
    CARDED = "carded"
    SETTLED = "settled"
    DEFAULTED = "defaulted"


@dataclass(frozen=True, slots=True)
class Asked:
    """What came of an ask: the row it left, and the answer the asker goes on with."""

    outcome: Outcome
    row: DeferredQuestion
    text: str = ""


class RecordFields(TypedDict, total=False):
    options_json: str
    options_hash: str
    parked_task: Task | None
    task_session: Session | None
    evidence: Mapping[str, object] | None
    private_context: Mapping[str, object] | None
    composed: bool
    step_task: Task | None
    refresh_unmirrored: Callable[[DeferredQuestion, DeferredQuestion], bool] | None


def record_internal(question: str, *, dedupe_marker: str = "", fields: RecordFields | None = None) -> DeferredQuestion:
    """A question for the factory's own agents; it carries no card and never reaches an admin."""
    given = fields or {}
    return DeferredQuestion.record(
        question,
        dedupe_marker=dedupe_marker,
        options_json=given.get("options_json", ""),
        options_hash=given.get("options_hash", ""),
        parked_task=given.get("parked_task"),
        task_session=given.get("task_session"),
        evidence=given.get("evidence"),
        composed=given.get("composed", False),
        step_task=given.get("step_task"),
    )


def ask(
    question: str,
    *,
    card: QuestionCard,
    marker: str,
    default: Default = FALLBACK,
    **fields: Unpack[RecordFields],
) -> Asked:
    """Record *card* when its kind is on the closed list; any other kind takes *default*, and that is reported."""
    if card_kind(marker, card.decision) is not None:
        return Asked(Outcome.CARDED, DeferredQuestion.record(question, dedupe_marker=marker, card=card, **fields))
    return _apply_default(question, card, marker, default, fields)


def apply_rule(question: str, *, marker: str, rule: Default, about: Mapping[str, object]) -> Asked:
    """Settle *question* by an admins' recorded *rule* on an audited internal row: no card is raised."""
    return _settle_internal(question, marker, rule, about, {"evidence": about})


def _apply_default(question: str, card: QuestionCard, marker: str, default: Default, fields: RecordFields) -> Asked:
    offered = {"decision": card.decision.value, "offered": [option.label for option in card.options]}
    asked = _settle_internal(question, marker, default, offered, {**fields, "evidence": card.to_evidence()})
    if asked.outcome is Outcome.DEFAULTED:
        report(ReportKind.DEFAULT_APPLIED, subject=str(asked.row.pk))
    return asked


def _settle_internal(
    question: str, marker: str, default: Default, delegated: Mapping[str, object], fields: RecordFields
) -> Asked:
    held = DeferredQuestion.objects.filter(dedupe_marker=marker) if marker else DeferredQuestion.objects.none()
    if held.filter(audience=DeferredQuestion.Audience.ADMIN_QUESTION).exists():
        raise DeferredQuestionError(MARKER_BELONGS_TO_AN_ADMIN)
    if (prior := held.order_by("-pk").first()) is not None:
        return Asked(Outcome.SETTLED, prior, prior.answer_text)
    evidence = {**(fields.get("evidence") or {}), LADDER_STAMP: True}
    row = record_internal(question, dedupe_marker=marker, fields={**fields, "evidence": evidence})
    if not _recorded_here(row):
        return Asked(Outcome.SETTLED, row, row.answer_text)
    settled = row.apply_delegated(default.answer, actor=LADDER_RESOLVER, rule=default.rule, evidence=delegated)
    return Asked(Outcome.DEFAULTED, settled or row, default.answer)


def _recorded_here(row: DeferredQuestion) -> bool:
    """Whether *row* is an open internal row this call just made: the one kind of row the default may answer."""
    stamped = isinstance(row.evidence, dict) and row.evidence.get(LADDER_STAMP) is True
    return (
        stamped
        and row.audience == DeferredQuestion.Audience.INTERNAL
        and row.answered_at is None
        and row.dismissed_at is None
    )
