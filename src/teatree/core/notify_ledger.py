"""Durable audit-ledger operations for the bot→user notification egress.

The ``BotPing`` delivery-claim/status rows, the ``OutboundClaim`` audit row, and
the ``PendingChatInjection`` answered-stamp that :func:`teatree.core.notify.notify_user_outcome`
orchestrates around a DM. Split out of ``notify.py`` so the egress keeps the
orchestration and this module owns the durable-row mechanics. Every helper is
no-op-safe and never raises into the CLI turn (the egress's never-raise contract).
"""

import logging
import re

from django.db import DatabaseError, IntegrityError, transaction

from teatree.core.modelkit.notify_policy import DEFAULT_DELIVERY_DETAILS, DeliveryDetails, NotifyAudience
from teatree.core.notify_types import NotifyKind, NotifyOutcome, NotifyReason, RefusedTextError, blocked
from teatree.core.session_identity import current_session_id
from teatree.utils.overlay_pin import pinned_overlay_name

# Logs on the egress channel, not this module's own: the "DID NOT DELIVER" SHOUT
# and the ledger warnings are part of the notify egress's observable contract
# (doctor + assertLogs read them under ``teatree.core.notify``).
logger = logging.getLogger("teatree.core.notify")

# Idempotency-key convention for replies to a Slack-DM question:
# ``answer-<anything>-<slack_ts>``. ``slack_ts`` is the Slack message
# timestamp (e.g. ``1700000000.0001``) of the question the agent is
# answering. When notify_user sees a key with this shape it auto-stamps
# ``answered_at`` on the matching :class:`PendingChatInjection` row.
_ANSWER_KEY_PATTERN = re.compile(r"^answer-.+-(\d+\.\d+)$")


def already_sent_noop(idempotency_key: str) -> NotifyOutcome | None:
    """Fast SENT-idempotency no-op: a sent outcome if already delivered, else ``None``.

    An already-delivered key is a no-op even when the backend is unconfigured. A read-only
    lookup; the atomic ``claim_delivery`` is still the authoritative double-DM gate.
    ``None`` means "not yet SENT with a Slack ts — proceed". A ``DatabaseError`` fails
    closed (a named not-sent outcome) — never escapes the never-raise contract.
    """
    try:
        outcome = _sent_outcome(idempotency_key)
    except DatabaseError as exc:
        logger.warning("notify_user idempotency-ledger read failed for key=%s: %s", idempotency_key, exc)
        return blocked(NotifyReason.LEDGER_UNAVAILABLE, error=str(exc))
    if outcome is not None:
        logger.debug("notify_user idempotent no-op for key=%s", idempotency_key)
    return outcome


def _sent_outcome(idempotency_key: str) -> NotifyOutcome | None:
    """The ALREADY_SENT outcome naming the original Slack message, or ``None`` when no SENT row holds a ts."""
    from teatree.core.models import BotPing

    row = (
        BotPing.objects.filter(idempotency_key=idempotency_key, status=BotPing.Status.SENT)
        .exclude(posted_ts="")
        .first()
    )
    if row is None:
        return None
    return NotifyOutcome(
        sent=True,
        reason=NotifyReason.ALREADY_SENT,
        channel=row.channel_ref,
        ts=row.posted_ts,
        permalink=row.permalink,
    )


def claim_delivery_slot(
    idempotency_key: str,
    *,
    kind: str,
    text: str,
    details: DeliveryDetails = DEFAULT_DELIVERY_DETAILS,
) -> int | NotifyOutcome:
    """Atomically claim the right to deliver — the double-DM TOCTOU gate.

    Returns the claim row ID when this caller won the claim and must proceed to
    deliver; otherwise the early-exit outcome for ``notify_user``: an
    ALREADY_SENT idempotent no-op, or a not-sent outcome when a concurrent tick
    already claimed delivery or a ``DatabaseError`` forces a fail-closed.

    ``BotPing.claim_delivery`` mirrors the ``OnBehalfApproval.consume`` /
    ``LoopLease.acquire`` CAS doctrine: a ``select_for_update`` re-read
    inside one ``transaction.atomic`` so the second concurrent tick blocks
    on the row lock, then observes the SENDING row and stands down —
    exactly one tick delivers. A
    prior FAILED/NOOP row is a recoverable retry the winner replaces
    with a fresh SENDING claim. A ``DatabaseError`` must not escape the
    never-raise contract.
    """
    from teatree.core.models import BotPing, DeliveryClaim

    try:
        claim = BotPing.claim_delivery(idempotency_key, kind=kind, text=text, details=details)
    except DatabaseError as exc:
        logger.warning("notify_user delivery-claim access failed for key=%s: %s", idempotency_key, exc)
        return blocked(NotifyReason.LEDGER_UNAVAILABLE, error=str(exc))
    if isinstance(claim, int):
        return claim
    if claim == DeliveryClaim.ALREADY_SENT:
        logger.debug("notify_user idempotent no-op for key=%s", idempotency_key)
        try:
            outcome = _sent_outcome(idempotency_key)
        except DatabaseError as exc:
            return blocked(NotifyReason.LEDGER_UNAVAILABLE, error=str(exc))
        return outcome or blocked(NotifyReason.LEDGER_UNAVAILABLE, error="the SENT row vanished after the claim")
    if claim == DeliveryClaim.REFUSED:
        logger.debug("notify_user stands down on a refused key=%s", idempotency_key)
        return blocked(NotifyReason.REFUSED)
    logger.info("notify_user delivery already claimed by a concurrent tick for key=%s", idempotency_key)
    return blocked(NotifyReason.CLAIMED_BY_CONCURRENT_TICK)


def release_unsent_claim(idempotency_key: str, *, including_in_flight: bool = False) -> None:
    """Free *idempotency_key* when no message landed under it; never raises, a delivered row is never touched."""
    from teatree.core.models import BotPing

    try:
        BotPing.release_unsent(idempotency_key, including_in_flight=including_in_flight)
    except DatabaseError as exc:
        logger.warning("notify_user claim release failed for key=%s: %s", idempotency_key, exc)


def maybe_stamp_answered(*, idempotency_key: str, answering_slack_ts: str) -> None:
    """Auto-stamp ``PendingChatInjection.answered_at`` when this DM is a reply.

    Two trigger forms, both consulted (an explicit kwarg wins over the
    pattern-match — the kwarg is the canonical, programmatic form). One:
    ``answering_slack_ts="1700000000.0001"`` — the caller explicitly
    passes the Slack ts of the question being answered. Two:
    ``idempotency_key="answer-<anything>-<slack_ts>"`` — the agent used
    the answer-key convention; the ts is extracted from the suffix.

    The stamp keys on ``slack_ts`` alone, so a reply sent from one overlay's
    session clears a question recorded under a *different* overlay (the
    concurrent multi-overlay case); scoping by the active ``T3_OVERLAY_NAME``
    stamped 0 rows whenever the two overlays differed.
    """
    ts = answering_slack_ts
    if not ts:
        match = _ANSWER_KEY_PATTERN.match(idempotency_key)
        if match is None:
            return
        ts = match.group(1)
    # Deferred import (mirrors ``maybe_linkify`` in the egress module): the
    # answer-stamp is an opt-in side path; keeping
    # the model import out of module import time avoids
    # perturbing the module-import graph that the on-behalf gate and
    # notify suites rely on.
    from teatree.core.models import PendingChatInjection

    try:
        PendingChatInjection.agent_answered_question(ts)
    except Exception as exc:  # noqa: BLE001 — best-effort; never break notify_user
        logger.debug("notify_user answered_at stamp failed for ts=%s: %s", ts, exc)


COORDINATOR_REPLY_KEY_PREFIX = "coordinator-reply:"


def coordinator_reply_key(channel: str, posted_ts: str) -> str:
    return f"{COORDINATOR_REPLY_KEY_PREFIX}{channel}:{posted_ts}"


def record_outbound_claim(
    *,
    idempotency_key: str,
    target_url: str,
    channel: str,
    posted_ts: str,
) -> None:
    """Record an :class:`OutboundClaim` row for the outbound-audit verifier.

    Best-effort — never breaks the publish path. The audit scanner reads
    this ledger on the next tick and DMs the user on drift. Inlined here
    (instead of delegating to :func:`teatree.outbound_claim.record_claim`)
    because :mod:`teatree.outbound_claim` lives outside ``teatree.core``
    and adding ``teatree.core → teatree.outbound_claim`` would cycle
    through ``teatree.outbound_claim → teatree.core``.

    Unlike the sibling :func:`teatree.outbound_claim.record_claim` (which
    returns ``OutboundClaim | None``), this helper intentionally returns
    ``None``: there is no consumer of the row here (the publish path
    ignores it), so adding a return value would be dead code — a future
    sibling-sync pass should not "fix" this asymmetry.
    """
    from teatree.core.models import OutboundClaim

    session_id = current_session_id()
    overlay_name = pinned_overlay_name()
    try:
        with transaction.atomic():
            OutboundClaim.objects.get_or_create(
                idempotency_key=idempotency_key,
                defaults={
                    "kind": OutboundClaim.Kind.SLACK_DM.value,
                    "target_url": target_url,
                    "agent_session_id": session_id,
                    "extra": {
                        "channel": channel,
                        "ts": posted_ts,
                        "overlay": overlay_name,
                    },
                },
            )
    except IntegrityError:
        logger.debug("notify_user outbound-claim race on key=%s", idempotency_key)
    except DatabaseError as exc:
        logger.warning("notify_user outbound-claim DB failure for key=%s: %s", idempotency_key, exc)
    except Exception as exc:  # noqa: BLE001 — claim ledger is best-effort
        logger.debug("notify_user outbound-claim record failed for key=%s: %s", idempotency_key, exc)


def record_pulled(*, idempotency_key: str, kind: NotifyKind, text: str, audience: NotifyAudience) -> None:
    """Record an owner-audience status signal the classifier routed to the pulled surface.

    DEBUG, not the ERROR :func:`record_noop` shouts: nothing went wrong and nobody needs
    to act — the signal is exactly where it belongs. A ``DatabaseError`` is swallowed to
    keep the never-raise contract; the egress stands down on the classifier's verdict, not
    on this row, so a lost write cannot leak the signal back onto the DM channel.
    """
    from teatree.core.models import BotPing

    logger.debug("notify_user routed to the pulled surface: key=%s audience=%s", idempotency_key, audience.value)
    try:
        BotPing.record_pulled(idempotency_key, kind=kind.value, text=text, audience=audience.value)
    except DatabaseError as exc:
        logger.warning("notify_user pulled audit write failed for key=%s: %s", idempotency_key, exc)


def record_noop(
    *,
    idempotency_key: str,
    kind: NotifyKind,
    text: str,
    reason: NotifyReason,
    details: DeliveryDetails,
) -> None:
    """Record the un-sent notification and log it.

    WARNING level, not debug: nobody is watching the CLI turn this fires in, so the log line is one of the few
    traces a later investigation has. The durable ``BotPing`` row is read back by
    ``teatree.cli.doctor.checks_slack_roundtrip``.
    """
    from teatree.core.models import BotPing

    logger.warning(
        "notify_user DID NOT DELIVER — owner NOT notified. key=%s audience=%s reason=%s: %s",
        idempotency_key,
        details.audience,
        reason.value,
        reason.detail,
    )
    try:
        with transaction.atomic():
            BotPing.objects.create(
                idempotency_key=idempotency_key,
                kind=kind.value,
                status=BotPing.Status.NOOP,
                text=text,
                audience=details.audience,
                error_message=reason.detail,
                factory_wide=details.factory_wide,
            )
    except IntegrityError:
        logger.debug("notify_user noop race on key=%s", idempotency_key)
    except DatabaseError as exc:
        logger.warning("notify_user noop audit write failed for key=%s: %s", idempotency_key, exc)


def finalize_sent(*, claim_id: int, channel: str, posted_ts: str, permalink: str) -> None:
    """Stamp the claimed SENDING row terminal-SENT — never raises (the DM has landed)."""
    from teatree.core.models import BotPing

    try:
        BotPing.finalize_sent(
            claim_id,
            channel_ref=channel,
            posted_ts=posted_ts,
            permalink=permalink,
        )
    except DatabaseError as exc:
        # The DM has already landed; a locked/failed audit write must never
        # escape and break the caller's FSM transition (the never-raise
        # contract). Mirror ``record_outbound_claim``.
        logger.warning("notify_user sent-finalize write failed for claim=%s: %s", claim_id, exc)


def finalize_failed(*, claim_id: int, error: str | RefusedTextError, refused: bool = False) -> None:
    """Stamp the claimed SENDING row FAILED or hold a refused payload."""
    from teatree.core.models import BotPing

    if isinstance(error, RefusedTextError):
        logger.error("notify_user REFUSED (%s): %s", error.producer, NotifyReason.REFUSED.detail)
        refused = True
    try:
        BotPing.finalize_failed(claim_id, error=str(error), refused=refused)
    except DatabaseError as exc:
        logger.warning("notify_user failed-finalize write failed for claim=%s: %s", claim_id, exc)
