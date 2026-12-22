"""Dispatch evidence and provider reset times used when parking a task."""

import dataclasses
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from teatree.llm.anthropic_limits import LimitCause, LimitMatch, window_horizon
from teatree.utils.secrets import AccountPool

if TYPE_CHECKING:
    from teatree.agents.attempt_recorder import AttemptUsage


@dataclasses.dataclass(frozen=True, slots=True)
class LimitSignal:
    """What the attempt that hit the limit knows about itself — evidence, not disposal.

     ``sdk_resets_at`` and ``usage`` are both read off the SAME outcome that hit the limit:
    one is the SDK's own hint about when the window re-arms, the other is what that
     same result billed. ``account`` is the ``pass`` entry that dispatch signed with, resolved
     BEFORE the turn ran — the shared sticky pointer may name a different account by the time
     the limit is handled, so re-reading it there attributes the refusal to a bystander.
     Bundled so a park-chain function's signature does not grow every time a new fact about
     the triggering attempt needs threading through. The all-default ``LimitSignal()`` is the
     genuinely pre-dispatch case — nothing observed yet.
    """

    sdk_resets_at: int | None = None
    usage: "AttemptUsage | None" = None
    account: str = ""
    pool: AccountPool | None = None


@dataclasses.dataclass(frozen=True, slots=True)
class ParkOptions:
    summary: str = ""
    #: False for a wait no model provider caused, so the approver is not told that one refused.
    provider_refused: bool = True
    #: The account the refusal came from, when the park attempt itself signed with none.
    account: str = ""
    pool: AccountPool | None = None


_PROVIDER_PARK = ParkOptions()

#: The genuinely pre-dispatch case — nothing observed yet. A module-level singleton rather
#: than ``LimitSignal()`` inline in each signature (both fields are immutable, so sharing
#: this one instance is safe; ruff B008 bans a call directly in an argument default).
_NO_SIGNAL = LimitSignal()

#: How far ahead an ALREADY-ELAPSED reset is clamped when parking. A park keyed on a past
#: instant is dead on arrival — ``usage_window_recovery`` clears it on its very next tick, so
#: a caller that keeps re-deriving an elapsed reset re-parks at the poll cadence. A stale
#: reset means the true re-arm instant is UNKNOWN (an outage artefact, a clock skew, an SDK
#: processing delay), not that the lane is free, so the park is kept — just pushed far enough
#: ahead to be a real quiesce and re-checked soon after.
ELAPSED_RESET_GRACE = timedelta(minutes=5)


def effective_resets_at(cause: LimitCause, sdk_resets_at: datetime | None, now: datetime) -> datetime | None:
    """The instant the window re-arms — the SDK's ``resets_at`` when present, else the horizon.

    ``None`` when the cause has no time-based recovery (API-credit exhaustion): there is
    nothing to re-arm to, so the caller does NOT park (it records a terminal FAILED —
    the operator must add credits). The cause is checked FIRST: an ``overage`` rejection
    maps to :class:`LimitCause.API_CREDIT` yet can still carry a top-level ``resets_at``
    on the SDK event, so trusting that value before the cause would park a
    credit-exhausted lane and spin it (park → recover → re-dispatch → re-park). A
    horizonless cause is terminal even when the SDK reports a reset.
    """
    horizon = window_horizon(cause)
    if horizon is None:
        return None
    return sdk_resets_at if sdk_resets_at is not None else now + horizon


def _future_park_instant(reset: datetime, moment: datetime) -> datetime:
    """*reset* if it is still ahead, else *moment* + :data:`ELAPSED_RESET_GRACE`.

    The one clamp both park writers apply, so neither can persist a
    :class:`~teatree.core.models.UsageWindowState` that the recovery chain clears on its very
    next tick (a self-clearing window notifies the owner and re-parks at the poll cadence).
    An elapsed reset is not evidence the lane is usable — only that the recorded instant is
    stale — so the window is kept and re-checked after the grace, never dropped.
    """
    return reset if reset > moment else moment + ELAPSED_RESET_GRACE


def _epoch_to_datetime(epoch: int | None) -> datetime | None:
    """Convert the SDK's ``RateLimitInfo.resets_at`` Unix timestamp to an aware datetime."""
    if epoch is None:
        return None
    try:
        return datetime.fromtimestamp(epoch, tz=UTC)
    except (ValueError, OverflowError, OSError):
        return None


def _reported_reset(match: LimitMatch, signal: LimitSignal) -> datetime | None:
    """The reset the triggering result reported — the SDK's typed instant, else one its error text stated."""
    return _epoch_to_datetime(signal.sdk_resets_at) or match.stated_reset
