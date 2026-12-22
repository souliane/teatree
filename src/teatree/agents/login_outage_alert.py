import logging
from collections.abc import Callable
from datetime import UTC, datetime

from django.utils import timezone

from teatree.agents.credential_policy import SubscriptionFallback, paid_lanes
from teatree.config import get_effective_settings
from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.notify import NotifyKind
from teatree.credential_config import api_key_lane_available
from teatree.credential_inventory import CredentialIdle
from teatree.paid_gate import PaidVerdict


def _where_runs_go() -> str:
    if not paid_lanes(get_effective_settings()):
        return "nowhere: the route order lists no paid route, so runs wait for a login"
    if not api_key_lane_available():
        return "nowhere yet: no API key can serve, so runs wait for a login or a key"
    return "the API key"


def announce_every_login_out(verdict: PaidVerdict, notify: Callable[..., object], logger: logging.Logger) -> None:
    """One admin notice per API-fallback outage or expected-idle episode, through the normal delivery ledger."""
    try:
        idle = CredentialIdle.read(timezone.now())
        if idle is not None:
            text = idle.description
            key = f"credential-idle:{idle.outage}"
        elif verdict.every_login_out:
            text = f"Every subscription login is out. Runs go to {_where_runs_go()}. " + "; ".join(
                map(str, verdict.logins)
            )
            key = f"all-logins-out:{verdict.outage}"
        else:
            return
        notify(
            text,
            kind=NotifyKind.INFO,
            idempotency_key=key,
            audience=NotifyAudience.ADMIN_ESCALATION,
            factory_wide=True,
        )
    except Exception:
        logger.warning("owner alert that every login is out failed — continuing", exc_info=True)


def announce_paid_order_stuck(reset: datetime, notify: Callable[..., object], logger: logging.Logger) -> None:
    """Tell the owner once per plan reset that runs wait although an API key could serve them."""
    try:
        reason = SubscriptionFallback(timezone.now()).stuck_reason()
        if reason is None:
            return
        notify(
            "The factory stopped dispatching although an API key is healthy: no subscription login can serve and none "
            f"is measured spent, so no paid route opens ({reason}). Work resumes on the plans at "
            f"{reset.astimezone(UTC):%Y-%m-%d %H:%M} UTC unless a login is renewed or the refusal is fixed.",
            kind=NotifyKind.INFO,
            idempotency_key=f"paid_order_stuck:{reset.isoformat()}",
            audience=NotifyAudience.ADMIN_ESCALATION,
        )
    except Exception:
        logger.warning("owner alert for a stuck paid order failed — continuing", exc_info=True)
