"""Re-derive a listener grant from the card that showed its permission; nothing is written unless asked to apply."""

import logging
from dataclasses import dataclass

from teatree.core.answering.owner_grant_scope import answers_yes, card_scope
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.owner_grant import OwnerGrant
from teatree.core.owner_grant_source import LISTENER_PREFIX, slack_source

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class GrantRepair:
    grant: int
    card: int
    gates: tuple[str, ...]
    subject: str
    new_gates: tuple[str, ...]
    new_subject: str

    def __str__(self) -> str:
        return (
            f"owner grant {self.grant} from card {self.card}: gates {','.join(self.gates)} to "
            f"{','.join(self.new_gates)}, subject {self.subject} to {self.new_subject}"
        )


def _repairs_of(card: DeferredQuestion) -> list[GrantRepair]:
    scope = card_scope(card)
    if scope is None or not answers_yes(card, card.answer_text):
        return []
    gates = sorted(scope.gates)
    recorded = OwnerGrant.objects.filter(
        recorded_by__startswith=LISTENER_PREFIX,
        source=slack_source(card.slack_channel, card.slack_ts),
        quote=card.answer_text,
    )
    return [
        GrantRepair(grant.pk, card.pk, tuple(grant.gates), grant.subject, tuple(gates), scope.subject)
        for grant in recorded
        if (grant.gates, grant.subject) != (gates, scope.subject)
    ]


def repair_recorded_grants(*, apply: bool = False) -> list[GrantRepair]:
    """The grants that differ from what their card showed; written back, and logged, only when *apply* is set."""
    cards = DeferredQuestion.objects.filter(
        evidence__has_key="allows_gate", answered_at__isnull=False, slack_ts__gt=""
    ).order_by("pk")
    repairs = [repair for card in cards for repair in _repairs_of(card)]
    if apply:
        for repair in repairs:
            OwnerGrant.objects.filter(pk=repair.grant).update(gates=list(repair.new_gates), subject=repair.new_subject)
            logger.info("Repaired %s", repair)
    return repairs
