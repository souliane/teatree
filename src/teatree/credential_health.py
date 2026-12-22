"""The health of one credential source: its classes, what sets a source aside, and what brings it back.

The verdict is stored in :class:`~teatree.core.models.AnthropicTokenUsage`, the cache the routing
selector already skips on, so an OAuth login and a metered API key are set aside and offered again
by the same rule. The row keeps why the source is out (its short-window status), when that was last
checked and the fingerprint of the credential it was observed on, so a restarted worker skips it too.
"""

import datetime as dt
import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from enum import StrEnum

from teatree.core.models.anthropic_token_usage import (
    HEALTH_TTL,
    AnthropicTokenUsage,
    TokenHealthReading,
    fingerprint_token,
)
from teatree.credential_readings import held_exhaustion, unverified_exhaustion
from teatree.llm.anthropic_limits import METERED_KEY_REFUSAL_CAUSES, LimitCause
from teatree.utils.secrets import SecretReader, SecretStoreError

logger = logging.getLogger(__name__)


class SourceHealth(StrEnum):
    CREDIT_EXHAUSTED = "credit_exhausted"
    RATE_LIMITED = "rate_limited"
    USAGE_WINDOW = "usage_window"
    INVALID = "invalid"
    STORE_UNREADABLE = "store_unreadable"
    UNKNOWN = "unknown"


_HEALTH_OF_CAUSE: dict[LimitCause, SourceHealth] = {
    LimitCause.API_CREDIT: SourceHealth.CREDIT_EXHAUSTED,
    LimitCause.PROVIDER_ACCESS_DENIED: SourceHealth.INVALID,
    LimitCause.RATE_LIMIT: SourceHealth.RATE_LIMITED,
    LimitCause.SUBSCRIPTION_SESSION: SourceHealth.USAGE_WINDOW,
    LimitCause.SUBSCRIPTION_WEEKLY: SourceHealth.USAGE_WINDOW,
}

#: No reset ends these: the source stays out until its stored credential changes or a probe reads it healthy.
HELD_UNTIL_CHANGED = frozenset(_HEALTH_OF_CAUSE[cause] for cause in METERED_KEY_REFUSAL_CAUSES)
_HELD_STATUSES = frozenset(health.value for health in HELD_UNTIL_CHANGED)

RECHECK_EVERY = dt.timedelta(minutes=15)


def source_health(cause: LimitCause) -> SourceHealth:
    return _HEALTH_OF_CAUSE.get(cause, SourceHealth.UNKNOWN)


@dataclass(frozen=True, slots=True)
class WindowReset:
    at: dt.datetime
    weekly: bool = False


def set_aside(
    account: str, health: SourceHealth, *, now: dt.datetime, value: str | None = None, reset: WindowReset | None = None
) -> None:
    """Take *account* out of selection: held for a refusal with no reset, else until *reset* or the health TTL.

    *value* is the credential the refusal was observed on; ``None`` keeps the stored fingerprint.
    """
    window = reset or WindowReset(now + HEALTH_TTL)
    reading = (
        held_exhaustion(health.value)
        if health in HELD_UNTIL_CHANGED
        else unverified_exhaustion(resets_at=window.at, weekly=window.weekly, status=health.value)
    )
    fingerprint = None if value is None else fingerprint_token(value)
    AnthropicTokenUsage.objects.record(account, reading, now=now, token_fingerprint=fingerprint)
    logger.warning("Credential source %s set aside: %s", account, health.value)


def held_rows(accounts: Iterable[str], now: dt.datetime) -> list[AnthropicTokenUsage]:
    """The trusted rows of *accounts* stored under a held class."""
    return list(
        AnthropicTokenUsage.objects.filter(
            pass_path__in=list(accounts), valid_until__gt=now, status_5h__in=_HELD_STATUSES
        )
    )


def is_held(row: AnthropicTokenUsage) -> bool:
    return row.status_5h in _HELD_STATUSES


def recheck_held(
    accounts: Iterable[str],
    *,
    now: dt.datetime,
    read: SecretReader,
    probe: Callable[[str], TokenHealthReading | None],
) -> list[str]:
    """Offer again each held account whose stored credential changed or whose *probe* reading is healthy.

    A healthy reading *probe* takes is recorded, as is an exhausted one that states its reset; an exhausted one
    with no reset leaves the account held. An account held with no known fingerprint is never released unprobed.
    """
    released = []
    for row in held_rows(accounts, now):
        try:
            value = read(row.pass_path)
        except SecretStoreError:
            continue
        if not value:
            continue
        fingerprint = fingerprint_token(value)
        if row.token_fingerprint and fingerprint != row.token_fingerprint:
            row.release(now)
            released.append(row.pass_path)
        elif now - row.checked_at >= RECHECK_EVERY:
            reading = probe(value)
            if reading is None or (reading.is_exhausted and reading.frees_up_at is None):
                row.mark_rechecked(now, token_fingerprint=fingerprint)
                continue
            AnthropicTokenUsage.objects.record(row.pass_path, reading, now=now, token_fingerprint=fingerprint)
            if not reading.is_exhausted:
                released.append(row.pass_path)
    return released


def set_aside_reason(row: AnthropicTokenUsage) -> SourceHealth | None:
    """Why *row* is out of selection, or ``None`` when it is not; a measured exhaustion is a usage window."""
    if not row.is_exhausted:
        return None
    return SourceHealth(row.status_5h) if row.status_5h in SourceHealth else SourceHealth.USAGE_WINDOW


#: How a refused metered key's held marker reads in the token table, keyed by the stored marker.
KEY_REFUSAL_WORDS = {SourceHealth.CREDIT_EXHAUSTED.value: "out_of_credits", SourceHealth.INVALID.value: "invalid"}


def known_exhaustion(row: AnthropicTokenUsage) -> bool:
    """Credit refusal or measured quota exhaustion; auth, store and unverified faults never prove spent capacity."""
    reason = set_aside_reason(row)
    return reason is SourceHealth.CREDIT_EXHAUSTED or (reason is SourceHealth.USAGE_WINDOW and row.is_measured)


def describe_set_aside(accounts: Iterable[str], now: dt.datetime) -> list[str]:
    """One ``account: reason, checked <time>`` line per account of *accounts* out of selection at *now*."""
    rows = AnthropicTokenUsage.objects.filter(pass_path__in=list(accounts))
    return [
        f"{row.pass_path}: {reason.value}, checked {row.checked_at:%Y-%m-%d %H:%M}Z"
        for row in rows
        if row.is_ruled_out(now) and (reason := set_aside_reason(row)) is not None
    ]


def none_usable(accounts: Iterable[str], now: dt.datetime) -> bool:
    """Whether selection would find every one of *accounts* out, held or measured exhausted."""
    pool = list(accounts)
    rows = AnthropicTokenUsage.objects.filter(pass_path__in=pool)
    return bool(pool) and sum(row.is_ruled_out(now) for row in rows) == len(pool)


def fully_held(accounts: Iterable[str], now: dt.datetime) -> bool:
    """Whether every one of *accounts* is held, so nothing but a changed or refunded credential resumes the pool."""
    pool = list(accounts)
    return bool(pool) and len(held_rows(pool, now)) == len(pool)
