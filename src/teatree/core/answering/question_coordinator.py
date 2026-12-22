"""Reuse an exact owner answer for a repeated architecture question."""

import dataclasses
import logging
from collections.abc import Mapping

from django.db import DatabaseError, transaction

from teatree.core import notify
from teatree.core.modelkit.answer_text import stops_here
from teatree.core.modelkit.gate_registry import RULE_DECIDED, get_resolver
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import QuestionCard
from teatree.core.models.answer_resumes import resume_as_the_answer_lands
from teatree.core.models.deferred_question import DeferredQuestion, DeferredQuestionAudit
from teatree.core.models.question_actions import COORDINATED_AUDIT_ACTION, is_action_question
from teatree.core.models.question_repeat import decision_identity
from teatree.core.models.question_subject import finished_subject_reason
from teatree.core.models.question_text import question_fingerprint
from teatree.core.owner_question_message import answered_line, closed_message, replace_root

logger = logging.getLogger(__name__)
_HEADLESS_MARKER_PARTS = 3


def eligible_for_coordination(row: DeferredQuestion) -> bool:
    card = QuestionCard.from_row(row.evidence, row.options_json) if isinstance(row.evidence, dict) else None
    return bool(
        row.is_pending
        and row.audience == DeferredQuestion.Audience.ADMIN_QUESTION
        and card is not None
        and card.decision == AdminDecision.ARCHITECTURE
        and not is_action_question(row)
        and not card.problems(row.question)
        and not card.names_rules_file(row.question)
        and finished_subject_reason(row) is None
    )


def matching_owner_basis(row: DeferredQuestion) -> DeferredQuestion | None:
    """Find a prior owner-channel answer with the same kind, options and normalized question."""
    if not eligible_for_coordination(row):
        return None
    fingerprint = question_fingerprint(row.question)
    candidates = (
        DeferredQuestion.objects.filter(
            audience=DeferredQuestion.Audience.ADMIN_QUESTION,
            answered_at__isnull=False,
            resolved_via__in=DeferredQuestion.OWNER_CHANNELS,
            evidence__decision=AdminDecision.ARCHITECTURE.value,
            options_hash=row.options_hash,
        )
        .exclude(pk=row.pk)
        .exclude(answer_text="")
        .order_by("-answered_at", "-pk")
    )
    for basis in candidates.iterator():
        if question_fingerprint(basis.question) == fingerprint and _basis_matches(row, basis):
            return basis
    return None


def _basis_matches(row: DeferredQuestion, basis: DeferredQuestion) -> bool:
    if not basis.answered_on_owner_channel or not basis.answer_text or basis.pk == row.pk:
        return False
    if basis.options_hash != row.options_hash or question_fingerprint(basis.question) != question_fingerprint(
        row.question
    ):
        return False
    if not isinstance(row.evidence, dict) or not isinstance(basis.evidence, dict):
        return False
    row_card = QuestionCard.from_row(row.evidence, row.options_json)
    basis_card = QuestionCard.from_row(basis.evidence, basis.options_json)
    if row_card is None or basis_card is None:
        return False
    if basis_card.decision is not AdminDecision.ARCHITECTURE or basis_card.problems(basis.question):
        return False
    return (
        not is_action_question(basis)
        and _same_producer(row.dedupe_marker, basis.dedupe_marker)
        and decision_identity(row, row_card) == decision_identity(basis, basis_card)
    )


def _same_producer(marker: str, basis_marker: str) -> bool:
    if marker == basis_marker:
        return True
    parts = marker.split(":")
    basis_parts = basis_marker.split(":")
    return (
        len(parts) == len(basis_parts) == _HEADLESS_MARKER_PARTS
        and parts[0] == basis_parts[0] == "needs-input"
        and parts[1].isdecimal()
        and basis_parts[1].isdecimal()
        and parts[2] == basis_parts[2]
    )


@dataclasses.dataclass(frozen=True, slots=True)
class Delegation:
    """Who answers a card for the owner, under which rule and on what evidence; ``action`` names the audit row."""

    actor: str
    rule: str
    evidence: Mapping[str, object]
    action: str = "answered"


def settle_as_agent(row: DeferredQuestion, answer: str, delegation: Delegation) -> DeferredQuestion | None:
    """Resolve a pending card for the owner through ``apply_delegated``, resuming its parked task and closing it."""
    with transaction.atomic():
        resolved = row.apply_delegated(
            answer,
            actor=delegation.actor,
            rule=delegation.rule,
            evidence=delegation.evidence,
            action=delegation.action,
        )
        if resolved is None:
            return None
        _resume_parked_task(resolved, answer)
    _close_card(resolved)
    return resolved


def settle_under_grant(
    row: DeferredQuestion, answer: str, *, action: str, note: str, resolver_id: str
) -> DeferredQuestion | None:
    """Resolve a pending card with the owner's recorded grant as the answer's source, audited under that grant."""
    with transaction.atomic():
        resolved = row.apply_answer(answer, resolved_via=DeferredQuestion.ResolvedVia.AGENT)
        if resolved is None:
            return None
        DeferredQuestionAudit.objects.create(
            question=resolved, action=action, answer_text=answer, note=note, resolver_id=resolver_id
        )
        _resume_parked_task(resolved, answer)
    _close_card(resolved)
    return resolved


def _resume_parked_task(resolved: DeferredQuestion, answer: str) -> None:
    if finished_subject_reason(resolved) is None and not stops_here(answer):
        resume_as_the_answer_lands(resolved, answer=answer)


def _close_card(resolved: DeferredQuestion) -> None:
    if resolved.slack_ts and (backend := notify.resolve_owner_dm_backend()[0]) is not None:
        replace_root(resolved, closed_message(resolved, answered_line(resolved)), backend)


def coordinate_answer(row: DeferredQuestion, basis: DeferredQuestion, answer: str) -> DeferredQuestion | None:
    """Consume a pending architecture card with an answer grounded in a matching owner card."""
    if not eligible_for_coordination(row) or basis.answer_text != answer or not _basis_matches(row, basis):
        return None
    get_resolver(RULE_DECIDED)("card_precedent", row, basis)
    delegation = Delegation(
        actor="coordinator",
        rule=f"Owner answer on question {basis.pk}",
        evidence={"owner_question": basis.pk},
        action=COORDINATED_AUDIT_ACTION,
    )
    return settle_as_agent(row, answer, delegation)


def try_coordinate(row: DeferredQuestion) -> bool | None:
    """True for a reused answer, False for a still-pending card, None when no further transition is warranted."""
    if not row.is_pending:
        return None
    if row.audience != row.Audience.ADMIN_QUESTION:
        return False
    try:
        with transaction.atomic():
            basis = matching_owner_basis(row)
        if basis is None:
            return False
        if coordinate_answer(row, basis, basis.answer_text) is not None:
            return True
        with transaction.atomic():
            row.refresh_from_db()
    except DatabaseError:
        logger.warning("Could not coordinate question %s; owner card remains pending", row.pk, exc_info=True)
        return None
    return False if row.is_pending else None


def coordinate_pending(rows: list[DeferredQuestion]) -> list[DeferredQuestion]:
    """Resolve exact repeats before any caller counts or posts the owner backlog."""
    return [row for row in rows if try_coordinate(row) is not True and row.is_pending]
