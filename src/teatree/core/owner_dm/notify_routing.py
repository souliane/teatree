"""Where an owner notification goes before any chat is asked: the dashboard, the pulled surface or the log alone."""

import logging

from teatree.core.backend_factory import OwnerMessagingTransport
from teatree.core.modelkit.dm_channel_policy import DmChannel, classify
from teatree.core.modelkit.notify_policy import ADMIN_AUDIENCES, DeliveryDetails, NotifyAudience
from teatree.core.notify_ledger import claim_delivery_slot, finalize_sent, record_noop, record_pulled
from teatree.core.notify_types import NotifyKind, NotifyOutcome, NotifyReason, blocked

logger = logging.getLogger(__name__)

#: A card is read and answered in the inbox, so its question is not written to the dashboard a second time.
ON_THE_DASHBOARD = ADMIN_AUDIENCES - {NotifyAudience.ADMIN_QUESTION}
_DASHBOARD_VALUES = frozenset(audience.value for audience in ON_THE_DASHBOARD)


def preflight_result(
    audience: NotifyAudience,
    idempotency_key: str,
    *,
    kind: NotifyKind,
    text: str,
    requested_push: bool = False,
) -> NotifyOutcome | None:
    """Resolve the pre-delivery short-circuits — an outcome to stop, ``None`` to proceed.

    An INTERNAL audience is logged and terminally recorded (never DM'd, deny-by-default), and a status signal the
    push/pull classifier routes to PULL is recorded for the pulled surface. A message for a person that proceeds is
    written to the dashboard first, so a chat only ever mirrors it.
    """
    from teatree.core.models import BotPing
    from teatree.core.owner_dm.dashboard_channel import record_factory_message

    if audience == NotifyAudience.INTERNAL:
        logger.info("notify_user INTERNAL (log-only, not DM'd) key=%s: %s", idempotency_key, text[:120])
        BotPing.record_logged(idempotency_key, kind=kind.value, text=text, audience=audience.value)
        return blocked(NotifyReason.INTERNAL_AUDIENCE)
    if classify(audience=audience, idempotency_key=idempotency_key, requested_push=requested_push) is DmChannel.PULL:
        record_pulled(idempotency_key=idempotency_key, kind=kind, text=text, audience=audience)
        return blocked(NotifyReason.ROUTED_TO_PULL)
    if audience in ON_THE_DASHBOARD:
        record_factory_message(text, key=idempotency_key)
    return None


def unrouted(
    reason: NotifyReason, idempotency_key: str, *, kind: NotifyKind, text: str, details: DeliveryDetails
) -> NotifyOutcome:
    """A notice no chat carries. With no chat set up that is the normal state: the dashboard is its delivery.

    A refusal gets its ledger row and log line, except a factory alert with no route: that is one report a day instead.
    """
    if reason is NotifyReason.NO_MESSAGING_BACKEND and not OwnerMessagingTransport.chat_is_set_up():
        if details.audience in _DASHBOARD_VALUES:
            return _delivered_on_the_dashboard(idempotency_key, kind=kind, text=text, details=details)
        return blocked(NotifyReason.ON_THE_DASHBOARD)
    if reason is not NotifyReason.NO_USER_ID or not details.factory_wide:
        record_noop(idempotency_key=idempotency_key, kind=kind, text=text, reason=reason, details=details)
    return blocked(reason)


def _delivered_on_the_dashboard(
    idempotency_key: str, *, kind: NotifyKind, text: str, details: DeliveryDetails
) -> NotifyOutcome:
    from teatree.core.owner_dm.dashboard_channel import delivered_on_the_dashboard

    claim = claim_delivery_slot(idempotency_key, kind=kind.value, text=text, details=details)
    if isinstance(claim, NotifyOutcome):
        return claim
    channel, ts = delivered_on_the_dashboard(text, key=idempotency_key)
    finalize_sent(claim_id=claim, channel=channel, posted_ts=ts, permalink="")
    return NotifyOutcome(sent=True, channel=channel, ts=ts, permalink="")


__all__ = ["ON_THE_DASHBOARD", "preflight_result", "unrouted"]
