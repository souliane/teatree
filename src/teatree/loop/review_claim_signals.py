"""Discovery-time review-claim primitives shared by scanners and the review chokepoint.

The review-claim discipline has two strata. The
*discovery* stratum — signal filtering and reaction dedup — is consumed by
the scanners (``slack_broadcasts`` queues review-intent dispatches and dedups
reactions; ``slack_review_intent`` filters the same signals). The *outcome*
stratum — posting the review-DONE reaction set — lives in
:mod:`teatree.loop.review_claim` and is driven by the FSM / ``t3 teatree review record``
path. The outcome stratum builds on this one.

The discovery stratum also carries a receipt from a verified mention to the reviewer lane.
"""

import logging
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING

from teatree.core.models.review_assignment import ReviewAssignment
from teatree.loop.loop_state_db import loop_held_in_db

if TYPE_CHECKING:
    from teatree.core.backend_protocols import MessagingBackend
    from teatree.scan_signal import ScanSignal
    from teatree.types import RawAPIDict

logger = logging.getLogger(__name__)

_REVIEW_LOOP_NAME = "review"


def review_loop_enabled() -> bool:
    """Read the current review-mini-loop enable state.

    DB-only: resolves through the durable ``LoopState`` control tier via
    :func:`teatree.loop.loop_state_db.loop_held_in_db`. A ``PAUSED`` / ``DISABLED``
    ``LoopState`` row durably stops review claims across a restart; an absent row
    or a runnable one leaves them running. This is the discovery-time claim gate,
    not a loop-run decision — it fails OPEN to enabled by design, so
    it intentionally does NOT read the ``Loop.enabled`` column (the loop-run sites
    — the loop tick and the off-live-tick loop gates — combine ``Loop.enabled``
    AND the ``LoopState`` hold via
    :func:`teatree.loop.loop_state_db.loop_state_admits`; this chokepoint
    suppresses over-claiming and must never silently swallow every review on an
    unreadable or absent row). There is no env kill-switch and no ``[loops]`` toml
    fallback — loop control is ``/loops`` + the DB only.

    Fail-safe: any read error resolves to enabled so an unreadable source never
    silently suppresses every review — the discovery-time claim removal is what
    cures the over-claim, not this gate.
    """
    try:
        return not loop_held_in_db(_REVIEW_LOOP_NAME)
    except Exception:  # noqa: BLE001 — an unreadable loop config must never wedge the scan.
        logger.debug("review_loop_enabled: config read failed — failing safe to enabled")
        return True


def resolve_self_slack_ids(backend: "MessagingBackend", *, user_id: str) -> frozenset[str]:
    """The admin's Slack id plus the bot's own: the identities whose reactions are the factory's.

    A colleague-facing reaction goes out under the admin's personal token, an internal one
    under the bot (``token_policy.channel_token``), so both ids are the factory's own.
    """
    ids = {user_id}
    try:
        bot_user = backend.auth_test().get("user_id")
    except Exception:
        logger.debug("auth.test unreadable — the reaction self-set narrows to the admin's id", exc_info=True)
        bot_user = None
    if isinstance(bot_user, str):
        ids.add(bot_user)
    return frozenset(sid for sid in ids if sid)


def reaction_claim_recorded(*, channel: str, ts: str, emoji: str) -> bool:
    """The ledger settles *emoji* there: placed, refused for good, or already the person's; nothing is sent again."""
    try:
        from teatree.core.models import OutboundClaim

        return OutboundClaim.objects.reaction_recorded(channel=channel, ts=ts, emoji=emoji)
    except Exception:  # noqa: BLE001 — ledger read must never crash a tick.
        return False


def record_reaction_claim(*, channel: str, ts: str, emoji: str, target_url: str = "", unplaced: str = "") -> None:
    """Record one reaction in the :class:`OutboundClaim` ledger, placed or *unplaced* and why; never raises."""
    try:
        from teatree.core.models import OutboundClaim

        if unplaced:
            OutboundClaim.objects.record_reaction_unplaced(
                channel=channel, ts=ts, emoji=emoji, reason=unplaced, target_url=target_url
            )
        else:
            OutboundClaim.objects.record_reaction(channel=channel, ts=ts, emoji=emoji, target_url=target_url)
    except Exception:  # noqa: BLE001 — ledger write must never break the post it audits.
        logger.debug("record_reaction_claim: ledger write failed for %s/%s :%s:", channel, ts, emoji)


def filter_review_intent_signals(signals: Iterable["ScanSignal"]) -> list["ScanSignal"]:
    """Drop every review-intent signal when the review loop is stopped (rule 2).

    A no-op when the review loop is enabled. When stopped, returns ``[]`` so
    no reviewer dispatch is queued and no statusline claim is shown — the
    loop respects "stop the review loop" without inventing a new flag.
    """
    if review_loop_enabled():
        return list(signals)
    return []


def mention_dispatch_receipt(assignment: ReviewAssignment) -> "RawAPIDict":
    if assignment.mention_dispatch == ReviewAssignment.MentionDispatch.PENDING:
        return {"review_assignment_id": assignment.pk, "review_assignment_ts": assignment.slack_ts}
    return {}


def cover_dispatched_mention(payload: Mapping[str, object]) -> None:
    assignment_id, ts = payload.get("review_assignment_id"), payload.get("review_assignment_ts")
    if isinstance(assignment_id, int) and isinstance(ts, str):
        ReviewAssignment.cover_mention(assignment_id, ts)


__all__ = [
    "cover_dispatched_mention",
    "filter_review_intent_signals",
    "mention_dispatch_receipt",
    "reaction_claim_recorded",
    "record_reaction_claim",
    "resolve_self_slack_ids",
    "review_loop_enabled",
]
