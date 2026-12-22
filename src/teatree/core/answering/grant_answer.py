"""An owner card the owner's recorded words already answer is settled with the grant as the source of the answer."""

from dataclasses import dataclass

from django.db import transaction

from teatree.core.answering.question_coordinator import settle_under_grant
from teatree.core.modelkit.card_option import Recommendation
from teatree.core.modelkit.escape_scope import EscapeScope
from teatree.core.modelkit.owner_action import OwnerActionKind, read_action
from teatree.core.modelkit.question_card import match_action_option
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.owner_grant import OwnerGrant
from teatree.core.models.owner_grant_use import OwnerGrantUse
from teatree.core.owner_grant_subjects import path_subjects, question_subjects
from teatree.hooks.grant_carve_out import carve_out_reason

OWNER_QUESTION_GATE = "owner_question"


@dataclass(frozen=True, slots=True)
class _Covered:
    grant: OwnerGrant
    gate: str
    subject: str
    audit_action: str


def _covering_question(row: DeferredQuestion) -> _Covered | None:
    grant = OwnerGrant.objects.covering(OWNER_QUESTION_GATE, question_subjects(row))
    return _Covered(grant, OWNER_QUESTION_GATE, f"question:{row.pk}", "granted") if grant else None


def _covering_escape(row: DeferredQuestion, answer: str, scope: EscapeScope) -> _Covered | None:
    option = match_action_option(row.options_json, answer)
    if not Recommendation.of(row.options_json).picks(option) or carve_out_reason(scope.excerpt) is not None:
        return None
    subjects = path_subjects(scope.subject)
    grant = OwnerGrant.objects.covering(scope.gate, subjects)
    return _Covered(grant, scope.gate, subjects[0] if subjects else scope.subject, "carried_out") if grant else None


def _covered(row: DeferredQuestion, answer: str) -> _Covered | None:
    action = read_action(row.evidence)
    if action is None:
        return _covering_question(row)
    if action["kind"] != OwnerActionKind.ESCAPE:
        return None
    scope = EscapeScope(**action["scope"])
    if action["target"] != scope.gate or action["binding"] != scope.binding():
        return None
    return _covering_escape(row, answer, scope)


def answer_with_grant(row: DeferredQuestion, answer: str, *, actor: str) -> OwnerGrant | None:
    """Settle the pending owner card *row* under a covering grant; a void or waiver card only its own button answers."""
    covered = _covered(row, answer)
    if covered is None:
        return None
    with transaction.atomic():
        resolved = settle_under_grant(
            row,
            answer,
            action=covered.audit_action,
            note=covered.grant.citation(),
            resolver_id=f"grant:{covered.grant.pk}",
        )
        if resolved is None:
            return None
        OwnerGrantUse.objects.create(
            grant=covered.grant,
            gate=covered.gate,
            actor=actor,
            subject=covered.subject,
            verified=covered.grant.quote_found,
        )
    return covered.grant
