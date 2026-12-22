"""Notification-relevance audience taxonomy — the deny-by-default owner-DM policy.

Every :func:`teatree.core.notify.notify_user` call declares WHO the DM is for.
The owner reads only four classes of bot→user DM: a real question needing their
decision (:attr:`~NotifyAudience.ADMIN_QUESTION`), a shipped/merged delivery
(:attr:`~NotifyAudience.ADMIN_DELIVERY`), an outage/HALT escalation
(:attr:`~NotifyAudience.ADMIN_ESCALATION`), and an outward-facing act on a
colleague's work (:attr:`~NotifyAudience.COLLEAGUE_ACTION`). Everything else —
flag signals, substrate holds, waiting digests, provision/scope/preset internals
— is :attr:`~NotifyAudience.INTERNAL`: it is logged and terminally recorded, but
never DM'd.

Audience answers WHO a notification is for; it does not answer whether that person
should be INTERRUPTED for it. That second question has its own classifier,
:mod:`teatree.core.modelkit.dm_channel_policy`, which the egress consults after this
one: an :attr:`~NotifyAudience.ADMIN_DELIVERY` or
:attr:`~NotifyAudience.ADMIN_ESCALATION` notification reaches Slack only if its signal
is registered as worth a push, and is otherwise recorded for the pulled surface. So the
four owner audiences below name the owner's four concerns, not four guaranteed DMs.

The policy is deliberately closed and coupling-light (stdlib only) so the
``BotPing`` model can import it to filter its re-delivery backlog without a cycle.
Its owner timing constants are shared with Django models and the pre-app preset
resolver without importing the re-ask scheduler during CLI startup.
"""

import enum
from dataclasses import dataclass

ACTIVE_SCHEDULE_SETTING = "active_loop_schedule"


class NotifyAudience(enum.StrEnum):
    """Who a bot→user notification is for — the routing decision for ``notify_user``."""

    ADMIN_QUESTION = "owner_question"
    ADMIN_DELIVERY = "owner_delivery"
    ADMIN_ESCALATION = "owner_escalation"
    COLLEAGUE_ACTION = "colleague_action"
    INTERNAL = "internal"


@dataclass(frozen=True, slots=True)
class DeliveryDetails:
    audience: str = ""
    factory_wide: bool = False
    blocks_digest: str = ""


DEFAULT_DELIVERY_DETAILS = DeliveryDetails()


#: The audiences the owner actually reads — the only ones a DM is sent for and the
#: only ones the cross-tick drain re-delivers. ``INTERNAL`` is excluded by design.
ADMIN_AUDIENCES: frozenset[NotifyAudience] = frozenset(
    {
        NotifyAudience.ADMIN_QUESTION,
        NotifyAudience.ADMIN_DELIVERY,
        NotifyAudience.ADMIN_ESCALATION,
        NotifyAudience.COLLEAGUE_ACTION,
    }
)

#: The ``.value`` strings of :data:`ADMIN_AUDIENCES` — the form persisted on the
#: ``BotPing.audience`` column, so the model can filter without importing the enum
#: type into a QuerySet ``__in`` lookup.
ADMIN_AUDIENCE_VALUES: frozenset[str] = frozenset(a.value for a in ADMIN_AUDIENCES)


__all__ = [
    "ACTIVE_SCHEDULE_SETTING",
    "ADMIN_AUDIENCES",
    "ADMIN_AUDIENCE_VALUES",
    "DEFAULT_DELIVERY_DETAILS",
    "DeliveryDetails",
    "NotifyAudience",
]
