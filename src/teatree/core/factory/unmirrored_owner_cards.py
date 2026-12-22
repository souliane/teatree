"""Standing health signal for an owner card that still has no Slack thread a minute after it was recorded."""

from datetime import timedelta

from django.utils import timezone

from teatree.core.backend_factory import OwnerMessagingTransport
from teatree.core.factory.health_signal import HealthSignal, SignalCollection
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.known_issue import KnownIssue
from teatree.core.models.question_subject import blocks_a_merge
from teatree.core.notify_question_drains import night_hold_now

UNMIRRORED_CARD_AGE = timedelta(seconds=60)
_TITLE_CHARS = 60


def unmirrored_owner_card_signals() -> SignalCollection:
    if not OwnerMessagingTransport.chat_is_set_up():
        return SignalCollection(())
    cutoff = timezone.now() - UNMIRRORED_CARD_AGE
    late = DeferredQuestion.unmirrored_pending().filter(created_at__lt=cutoff)
    owed = [card for card in late if blocks_a_merge(card)] if night_hold_now() else late
    return SignalCollection(
        tuple(
            HealthSignal(
                fingerprint=f"unmirrored-owner-card:{card.pk}",
                severity=KnownIssue.Severity.WARNING,
                kind="unmirrored_owner_card",
                summary=f"owner card {card.pk} ({card.question[:_TITLE_CHARS]}) has had no Slack thread for a minute",
            )
            for card in owed
        )
    )
