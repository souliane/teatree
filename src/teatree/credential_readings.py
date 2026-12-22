"""Probe snapshots translated into the token-health cache's value object."""

import datetime as dt

from teatree.core.models.anthropic_token_usage import REJECTED_STATUS, TokenHealthReading, UnifiedVerdict
from teatree.llm.rate_limits import MeteredKeySnapshot, RateLimitSnapshot


def reading_from(snapshot: RateLimitSnapshot) -> TokenHealthReading:
    """Translate a foundation ``RateLimitSnapshot`` into the domain cache's value object."""
    return TokenHealthReading(
        organization_id=snapshot.organization_id,
        utilization_5h=snapshot.unified_5h_utilization,
        utilization_7d=snapshot.unified_7d_utilization,
        status_5h=snapshot.unified_5h_status,
        status_7d=snapshot.unified_7d_status,
        reset_5h=snapshot.unified_5h_reset,
        reset_7d=snapshot.unified_7d_reset,
        verdict=UnifiedVerdict(status=snapshot.unified_status, representative_claim=snapshot.representative_claim),
    )


def funded_reading(*, organization_id: str = "") -> TokenHealthReading:
    return TokenHealthReading(
        organization_id=organization_id,
        utilization_5h=None,
        utilization_7d=None,
        status_5h="",
        status_7d="",
        reset_5h=None,
        reset_7d=None,
    )


def funded_key_reading(snapshot: MeteredKeySnapshot) -> TokenHealthReading | None:
    """A funded metered key's healthy reading; ``None`` for one out of credits, which reports no window."""
    return None if snapshot.out_of_credits else funded_reading(organization_id=snapshot.organization_id)


def unverified_exhaustion(*, resets_at: dt.datetime, weekly: bool, status: str = "") -> TokenHealthReading:
    """The fallback verdict for an unprobeable account — a weekly hit blocks 7d, else 5h under *status*.

    Nothing here is measured, so ``verified=False`` caps its trust at ``HEALTH_TTL``: a
    wrong window or a wrong account self-corrects in minutes instead of days.
    """
    return TokenHealthReading(
        organization_id="",
        utilization_5h=None if weekly else 1.0,
        utilization_7d=1.0 if weekly else None,
        status_5h="" if weekly else status,
        status_7d=REJECTED_STATUS if weekly else "",
        reset_5h=None if weekly else resets_at,
        reset_7d=resets_at if weekly else None,
        verified=False,
    )


def held_exhaustion(status: str) -> TokenHealthReading:
    """The verdict for a source refused with no reset: out until its credential changes or a probe reads healthy."""
    return TokenHealthReading(
        organization_id="",
        utilization_5h=1.0,
        utilization_7d=None,
        status_5h=status,
        status_7d="",
        reset_5h=None,
        reset_7d=None,
        verified=False,
        held=True,
    )
