"""What settled a question row, read from the row and its audit trail: no column records it a second time."""

import enum
import math
from dataclasses import dataclass
from datetime import datetime
from typing import Final

from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.models.acting_admin import resolver_of
from teatree.core.models.deferred_question import DeferredQuestion, DeferredQuestionAudit
from teatree.core.models.question_actions import COORDINATED_AUDIT_ACTION
from teatree.core.owner_grant_source import SLACK_PREFIX


class ResolvedBy(enum.StrEnum):
    STANDING_RULE = "standing rule"
    EARLIER_ANSWER = "earlier answer"
    ADMIN = "admin"
    REQUESTER = "requester"


class CardClass(enum.StrEnum):
    SPEAK_FOR_AN_ADMIN = "speaking in an admin's name"
    NEW_MONEY = "new spending"
    IRREVERSIBLE = "irreversible deletion"
    OTHER = "anything else"


#: The only cards that reach a person; every other card is counted on the requests page.
PERSON_CARD_CLASSES: Final = {
    AdminDecision.PUBLIC_POST: CardClass.SPEAK_FOR_AN_ADMIN,
    AdminDecision.MONEY_OR_PLAN: CardClass.NEW_MONEY,
    AdminDecision.IRREVERSIBLE: CardClass.IRREVERSIBLE,
}


@dataclass(frozen=True, slots=True)
class Resolution:
    resolved_by: ResolvedBy
    source: str
    minutes: int


def _settled_at(row: DeferredQuestion) -> datetime | None:
    return row.answered_at or row.dismissed_at


def _resolving_audit(row: DeferredQuestion, settled_at: datetime) -> DeferredQuestionAudit | None:
    after = sorted(
        (audit for audit in row.audits.all() if audit.resolved_at >= settled_at),
        key=lambda audit: (audit.resolved_at, audit.pk),
    )
    return after[0] if after else None


def _by_and_source(row: DeferredQuestion, audit: DeferredQuestionAudit | None) -> tuple[ResolvedBy, str]:
    resolver = resolver_of(audit)
    note = audit.note if audit is not None else ""
    if audit is not None and audit.action == COORDINATED_AUDIT_ACTION:
        return ResolvedBy.EARLIER_ANSWER, note
    if row.resolved_via == DeferredQuestion.ResolvedVia.PERSON:
        return ResolvedBy.REQUESTER, resolver
    if (
        resolver.startswith(SLACK_PREFIX)
        or row.resolved_via in DeferredQuestion.ADMIN_ANSWER_CHANNELS
        or (row.resolved_via == DeferredQuestion.ResolvedVia.LOCAL and row.audience == row.Audience.ADMIN_QUESTION)
    ):
        return ResolvedBy.ADMIN, resolver.removeprefix(SLACK_PREFIX)
    return ResolvedBy.STANDING_RULE, note or row.dismissed_reason or resolver


def resolution_of(row: DeferredQuestion) -> Resolution | None:
    """``None`` while *row* is pending; read ``row.audits`` prefetched to keep a page's queries flat."""
    if (settled_at := _settled_at(row)) is None:
        return None
    resolved_by, source = _by_and_source(row, _resolving_audit(row, settled_at))
    minutes = math.ceil((settled_at - row.created_at).total_seconds() / 60)
    return Resolution(resolved_by, source, max(minutes, 0))


def card_class(row: DeferredQuestion) -> CardClass | None:
    """The class of an admin card; ``None`` for an internal row, which reaches nobody."""
    if row.audience != DeferredQuestion.Audience.ADMIN_QUESTION:
        return None
    decision = row.evidence.get("decision") if isinstance(row.evidence, dict) else None
    return next((cls for kind, cls in PERSON_CARD_CLASSES.items() if kind == decision), CardClass.OTHER)
