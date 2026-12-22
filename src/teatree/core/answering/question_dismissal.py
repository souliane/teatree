"""The dismissal sweep: each id in its own transaction, owner-limit cards kept for the owner."""

import dataclasses
from collections.abc import Iterable

from django.db import transaction

from teatree.core.modelkit.question_card import QuestionCard
from teatree.core.models.deferred_question import DeferredQuestion, DeferredQuestionAudit
from teatree.core.models.question_actions import dismiss_kept_for_owner


@dataclasses.dataclass(frozen=True, slots=True)
class DismissOutcome:
    dismissed: list[int]
    skipped: list[int]
    refused: list[tuple[int, str]]


def dismiss_each(
    question_ids: Iterable[int], *, reason: str, resolver_id: str, direct_owner: bool, dispatched: bool
) -> DismissOutcome:
    """Dismiss every id; one already resolved skips and one on an owner limit is refused, neither rolls back the rest.

    A ``DeferredQuestionError`` from the row's own consume propagates to the caller.
    """
    dismissed: list[int] = []
    skipped: list[int] = []
    refused: list[tuple[int, str]] = []
    for question_id in question_ids:
        with transaction.atomic():
            pending = (
                DeferredQuestion.objects.select_for_update()
                .filter(pk=question_id, answered_at__isnull=True, dismissed_at__isnull=True)
                .first()
            )
            if pending is not None and dismiss_kept_for_owner(
                pending, direct_owner=direct_owner, dispatched=dispatched
            ):
                card = QuestionCard.from_row(pending.evidence, pending.options_json)
                refused.append((question_id, card.decision.value if card is not None else "unknown decision"))
                continue
            row = DeferredQuestion.consume(question_id, dismissed_reason=reason)
            if row is None:
                skipped.append(question_id)
                continue
            row.resolved_via = DeferredQuestion.ResolvedVia.LOCAL
            row.save(update_fields=["resolved_via"])
            DeferredQuestionAudit.objects.create(
                question=row,
                action="dismissed",
                dismissed_reason=reason,
                resolver_id=resolver_id,
            )
            dismissed.append(row.pk)
    return DismissOutcome(dismissed=dismissed, skipped=skipped, refused=refused)
