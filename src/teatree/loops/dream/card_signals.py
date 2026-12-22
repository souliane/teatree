"""Findings a card's own record shows without reading a word of its conversation.

A signal comes from the card's metadata and its thread's rows: who answered, when, whether the answer was
applied, whether the question came again, whether a reply reads as a question. No message can forge one, make
the pass act, or name a destination. Each signal becomes one ledger row in the factory's own words that names
the step it would remove, cites the card by id, and points at the module that owns that step.
"""

import hashlib
import re
from enum import StrEnum

from teatree.core.answering.appliers import answer_has_no_reader, waits_for_an_admin
from teatree.core.modelkit.source_reference import source_reference
from teatree.core.models import ConsolidatedMemory, DeferredQuestion, PendingChatInjection
from teatree.core.models.question_text import question_fingerprint
from teatree.core.retention.owner_registry import dream_person_ids
from teatree.loops.dream._shared import SLACK_CARD_KIND, WEIGHT_CORRECTION
from teatree.loops.dream.card_corpus import PERSON_RESOLUTIONS, CardConversation, card_member_path
from teatree.loops.dream.replay import ConsolidationExtract


class CardSignal(StrEnum):
    ASKED_AGAIN = "asked_again"
    NOT_APPLIED = "not_applied"
    ASKED_MEANING = "asked_meaning"
    CHASED = "chased"


#: The step each signal would remove, and the module that owns it.
_STEPS = {
    CardSignal.ASKED_AGAIN: (
        "the factory asked an answered question again; it should find the earlier answer instead of raising the card",
        "src/teatree/core/models/deferred_question.py",
    ),
    CardSignal.NOT_APPLIED: (
        "an answered card was never applied; the answer should act on its own without a person asking again",
        "src/teatree/core/answering/appliers.py",
    ),
    CardSignal.ASKED_MEANING: (
        "a person had to ask what the card meant before answering; the card should say it plainly",
        "src/teatree/core/modelkit/question_card.py",
    ),
    CardSignal.CHASED: (
        "a person had to chase a result after answering; the answer should report its outcome without being asked",
        "src/teatree/loop/slack_answer/delivery.py",
    ),
}


def signals_of(conversation: CardConversation) -> list[CardSignal]:
    card = conversation.card
    signals: list[CardSignal] = []
    if any(earlier.answered_at and earlier.answered_at < card.created_at for earlier in conversation.repeats()):
        signals.append(CardSignal.ASKED_AGAIN)
    if (
        card.answered_at
        and card.resolved_via in PERSON_RESOLUTIONS
        and card.applied_at is None
        and (waits_for_an_admin(card) or answer_has_no_reader(card))
    ):
        signals.append(CardSignal.NOT_APPLIED)
    asking = [
        reply for reply in conversation.replies if re.search(PendingChatInjection.question_text_regex, reply.text)
    ]
    if card.answered_at and any(reply.received_at < card.answered_at for reply in asking):
        signals.append(CardSignal.ASKED_MEANING)
    if card.answered_at and any(reply.received_at > card.answered_at for reply in asking):
        signals.append(CardSignal.CHASED)
    return signals


def record_card_findings(extract: ConsolidationExtract, *, overlay: str) -> int:
    people = dream_person_ids()
    card_ids = [int(snippet.path.name) for snippet in extract.snippets if snippet.kind == SLACK_CARD_KIND]
    recorded = 0
    for card in DeferredQuestion.objects.filter(pk__in=card_ids).order_by("pk"):
        for signal in signals_of(CardConversation.read(card, people)):
            rule, destination = _STEPS[signal]
            fingerprint = hashlib.sha256(f"{signal}:{question_fingerprint(card.question)}".encode()).hexdigest()[:16]
            source = str(card_member_path(card.pk))
            ConsolidatedMemory.record_cluster(
                cluster_key=f"card-{signal}-{fingerprint}",
                rule=f"Card finding: {rule}.",
                source_files=[source],
                member_count=1,
                max_member_weight=WEIGHT_CORRECTION,
                is_binding=False,
                overlay=overlay,
                durable_destination=destination,
                verified_citation=source_reference(source),
            )
            recorded += 1
    return recorded
