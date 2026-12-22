"""Retry only the Slack reaction after a coordinator accepted the turn."""

import logging
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from django.db import transaction
from django.utils import timezone

from teatree.backends.slack.react_errors import SlackReactionError
from teatree.core.models import PendingChatInjection
from teatree.loop.slack_answer.coalescing import _Unit
from teatree.loop.slack_answer.in_flight import react_in_flight

if TYPE_CHECKING:
    from teatree.core.backend_protocols import MessagingBackend
    from teatree.loop.slack_answer.cycle import MessagingResolver

logger = logging.getLogger(__name__)
_RETRY_INTERVAL = timedelta(seconds=30)


def react_to_coordinator_dispatch(backend: "MessagingBackend", unit: _Unit) -> None:
    """Keep the precise lead and its coalesced rows durable before attempting the reaction."""
    lead = unit.lead
    with transaction.atomic():
        PendingChatInjection.objects.filter(
            pk__in=[row.pk for row in unit.rows],
            answer_kind=PendingChatInjection.AnswerKind.DELEGATED,
            loop_response_confirmed_at__isnull=True,
            coordinator_reaction_lead__isnull=True,
        ).update(coordinator_reaction_lead=lead)
        PendingChatInjection.objects.filter(pk=lead.pk).update(
            coordinator_reaction_retry_at=timezone.now() + _RETRY_INTERVAL
        )
    _deliver_reaction(backend, lead)


def retry_coordinator_reactions(resolve: "MessagingResolver", *, now: datetime, limit: int) -> None:
    """Claim due reaction attempts without re-entering the coordinator or reopening its accepted turn."""
    pending = PendingChatInjection.objects.filter(coordinator_reaction_retry_at__lte=now)
    for lead in pending.order_by("coordinator_reaction_retry_at", "pk")[:limit]:
        claimed = pending.filter(pk=lead.pk, coordinator_reaction_retry_at=lead.coordinator_reaction_retry_at).update(
            coordinator_reaction_retry_at=now + _RETRY_INTERVAL
        )
        if not claimed:
            continue
        try:
            if (backend := resolve(lead.overlay)) is not None:
                _deliver_reaction(backend, lead)
        except Exception as exc:  # noqa: BLE001 — one queued reaction cannot block the rest
            logger.warning("Coordinator reaction retry failed for message %s (%s)", lead.pk, type(exc).__name__)


def _deliver_reaction(backend: "MessagingBackend", lead: PendingChatInjection) -> None:
    try:
        react_in_flight(backend, _Unit([lead]))
    except SlackReactionError as refused:
        logger.warning(
            "Coordinator in-flight reaction for message %s refused by Slack: %s", lead.pk, refused.error_code
        )
        return
    except Exception as exc:  # noqa: BLE001 — no reaction failure can reopen the coordinator turn
        logger.warning("Coordinator in-flight reaction failed for message %s (%s)", lead.pk, type(exc).__name__)
        return
    with transaction.atomic():
        rows = PendingChatInjection.objects.filter(coordinator_reaction_lead=lead)
        for row in rows:
            row.observe_confirmed_loop_reply()
        rows.update(coordinator_reaction_lead=None, coordinator_reaction_retry_at=None)
