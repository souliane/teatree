"""A metered or paid-order key a refusal named, set aside until it may sign again."""

from datetime import datetime

from teatree.config import AgentHarnessProvider, get_effective_settings
from teatree.core.models import TaskAttempt
from teatree.credential_config import api_key_lane_available
from teatree.credential_health import source_health
from teatree.credential_recovery import set_account_aside
from teatree.llm.anthropic_limits import LimitCause
from teatree.paid_gate import open_plan_window

_POOL_KEY_PROVIDERS = frozenset(
    {AgentHarnessProvider.SUBSCRIPTION_THEN_API_KEY, AgentHarnessProvider.API_KEY, AgentHarnessProvider.ANTHROPIC_API}
)


def spend_metered_key(*, scope: str, lane: str, signer: str, moment: datetime, cause: LimitCause) -> datetime | None:
    """Set the metered key behind a refusal aside, and say when the task may run again.

    Called once a dispatch was refused for credit or access. ``None`` leaves the refusal to today's flow:
    any lane but the metered one, any provider outside the composite, ``api_key`` and ``anthropic_api``, or an
    ambient key (no *signer*) with no open plan window. *moment* means a key or the plans can serve now; a later
    instant is the open plan window's reset, the earliest anything can, and only the composite waits for it.
    The signer is the key the dispatch signed with, never the scope's shared active pick, which may name a bystander.
    """
    configured = get_effective_settings(scope or None).agent_harness_provider
    if lane != TaskAttempt.Lane.METERED or configured not in _POOL_KEY_PROVIDERS:
        return None
    window = open_plan_window(moment) if configured is AgentHarnessProvider.SUBSCRIPTION_THEN_API_KEY else None
    reset = window.resets_at if window is not None else None
    if not signer:
        return reset
    set_account_aside(signer, source_health(cause), now=moment)
    return moment if reset is None or api_key_lane_available(scope=scope) else reset


def spend_paid_order_key(*, signer: str, cause: LimitCause, moment: datetime) -> datetime:
    """A key the paid order signed with is set aside; the next dispatch takes another key or the next lane."""
    set_account_aside(signer, source_health(cause), now=moment)
    return moment
