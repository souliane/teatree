"""Outcome-stratum review-claim primitive: post the review-DONE reaction set.

The review-claim discipline has two strata. The *discovery*
stratum lives in :mod:`teatree.loop.review_claim_signals`; this is the *outcome*
stratum — the reaction set a FINISHED review posts on the MR's Slack broadcast.

It sits in its own module, carved DOWN below :mod:`teatree.loop.scanners`
alongside the discovery leaf, because both strata now have scanner callers:
:mod:`teatree.loop.scanners.review_done_ack` acks a review from the durable FSM
fact, so the ack must be reachable without an up-edge into the orchestration-top
:mod:`teatree.loop.review_claim` (which re-exports this for the
``review record`` call site).
"""

import logging
from typing import TYPE_CHECKING

from teatree.core.colleague_actions import REVIEW_DONE_REACTION_PREFIX
from teatree.core.on_behalf_egress import EgressKind, EgressOutcome, OnBehalfPostBlockedError, OnBehalfSlackEgress
from teatree.core.publishing.forge_head import ForgeHeadUnreadableError
from teatree.core.publishing.own_message_egress import (
    OwnMessageEgress,
    OwnMessageRefusedError,
    OwnReaction,
    OwnReactionBackend,
    holds_own_reaction,
    review_reaction_source,
)
from teatree.core.publishing.own_reactions import reacts_as_bot
from teatree.core.publishing.reaction_claims import (
    REACTION_MEANINGS,
    REVIEW_DONE_MEANINGS,
    Holders,
    ReactionRefusal,
    gate_still_holds,
    handled_here,
    hold_for_the_gate,
    holders_of,
    judge_reaction,
    lift_gate_hold,
)
from teatree.core.review.review_flow import true_of_message
from teatree.core.review.review_flow_state import review_decision
from teatree.loop.review_claim_signals import reaction_claim_recorded, record_reaction_claim
from teatree.loop.review_request_tracker import review_request_messages
from teatree.types import RawAPIDict
from teatree.utils.throttled_log import warn_throttled

if TYPE_CHECKING:
    from teatree.core.backend_protocols import MessagingBackend

logger = logging.getLogger(__name__)

REVIEW_DONE_EMOJIS: tuple[str, ...] = tuple(
    name for name, readings in REACTION_MEANINGS.items() if readings.on_merge_request in REVIEW_DONE_MEANINGS
)
REVIEW_ACK_WINDOW_HOURS = 24
#: A refusal repeats on every tick the ack scanner retries a review, so it is said once per message per that window.
_REPEAT_WARN_SECONDS = REVIEW_ACK_WINDOW_HOURS * 3600
_missing_message_logged: set[tuple[str, int]] = set()


def emit_review_done_reactions(
    *,
    slug: str,
    pr_id: int,
    messaging: "MessagingBackend | None",
    receipt: bool = True,
) -> list[str]:
    """Place the review reactions the review flow says are true of the PR on its Slack request message.

    Which ones is ``docs/blueprint/review-flow.md``; the green check is placed from the forge's approvals
    (``OutcomeReactor.sync_approval_check``). They are the factory's own, each at most once, and only on a message
    this instance handled. *receipt* False posts without the owner DM receipt. Returns the emojis posted; every one
    left out logs why.
    """
    if messaging is None:
        logger.info("emit_review_done_reactions: no reaction for %s#%s: no messaging backend", slug, pr_id)
        return []
    resolved = _slack_message_for_pr(slug, pr_id)
    if resolved is None:
        _log_missing_message(slug, pr_id)
        return []
    channel, ts, target_url = resolved
    if not handled_here(channel, ts):
        logger.info("emit_review_done_reactions: no reaction on %s/%s: this instance did not handle it", channel, ts)
        return []
    try:
        true_now = true_of_message([review_decision(target_url)])
    except ForgeHeadUnreadableError as unreadable:
        _warn_once_per_message(channel, ts, "unreadable", "no review reaction for %s: %s", target_url, unreadable)
        return []
    egress = OnBehalfSlackEgress(messaging)
    posted: list[str] = []
    for emoji in (name for name in REVIEW_DONE_EMOJIS if name in true_now):
        reaction = OwnReaction(channel, ts, emoji)
        if _held_or_settled(reaction, target_url):
            logger.info("emit_review_done_reactions: :%s: already on %s/%s for %s", emoji, channel, ts, target_url)
            continue
        try:
            response = _egress_react(egress, resolved, emoji, receipt=receipt)
        except OnBehalfPostBlockedError as blocked:
            logger.info("emit_review_done_reactions: review-DONE reaction gated: %s", blocked)
            hold_for_the_gate(reaction, blocked, target_url=target_url)
            break
        outcome = _settled_outcome(messaging, response, reaction, target_url=target_url)
        if outcome is EgressOutcome.POSTED:
            posted.append(emoji)
        elif outcome is EgressOutcome.REFUSED and response:
            error = response.get("error") or "no error given"
            _warn_once_per_message(
                channel,
                ts,
                f"refused:{error}",
                "emit_review_done_reactions: Slack refused :%s: on %s/%s: %s",
                emoji,
                channel,
                ts,
                error,
            )
    return posted


def retire_stale_review_done_reactions(
    messaging: "MessagingBackend", *, channel: str, ts: str, message: RawAPIDict, target: str
) -> list[str]:
    """Take back the factory's review-DONE reactions the judge no longer backs: a new head, an approval or a merge."""
    return [
        emoji
        for emoji in REVIEW_DONE_EMOJIS
        if isinstance(messaging, OwnReactionBackend)
        and holds_own_reaction(messaging, message, OwnReaction(channel, ts, emoji))
        and judge_reaction(channel=channel, ts=ts, emoji=emoji).contradicted
        and withdraw_own_reaction(
            messaging,
            OwnReaction(channel, ts, emoji),
            target=target,
            action=f"{REVIEW_DONE_REACTION_PREFIX}{emoji}:removed",
        )
    ]


def withdraw_own_reaction(messaging: "MessagingBackend", reaction: OwnReaction, *, target: str, action: str) -> bool:
    """Remove the factory's own reaction through the gated egress; any failure leaves it, logged once, never raised."""
    channel, ts, emoji = reaction.channel, reaction.ts, reaction.emoji
    try:
        source = review_reaction_source(reaction)
        if source is None:
            msg = "the review-request message has no persisted producer record"
            raise OwnMessageRefusedError(msg)  # noqa: TRY301 — the scan logs this refusal alongside transport failures.
        OwnMessageEgress(messaging).remove_review_reaction(source, reaction, target=target, action=action)
    except Exception as failed:  # noqa: BLE001 — a failed removal must never stop the scan that asked for it.
        kind = type(failed).__name__
        _warn_once_per_message(
            channel, ts, f"remove:{kind}", ":%s: left on %s/%s: %s: %s", emoji, channel, ts, kind, failed
        )
        return False
    return True


def settle_reaction_claim(
    messaging: "MessagingBackend", response: RawAPIDict, reaction: OwnReaction, *, target_url: str = ""
) -> bool:
    """Whether the reaction is on the message after recording the wire outcome."""
    return _settled_outcome(messaging, response, reaction, target_url=target_url) is not EgressOutcome.REFUSED


def _settled_outcome(
    messaging: "MessagingBackend", response: RawAPIDict, reaction: OwnReaction, *, target_url: str = ""
) -> EgressOutcome:
    """Record what the response proves and return whether this attempt placed the reaction.

    ``already_reacted`` proves the factory's own reaction only for an emoji counted per holder, reacting as the bot:
    the person's token reacts as the person, so one already there stays theirs. A refusal for good is never sent again.
    """
    channel, ts, emoji = reaction.channel, reaction.ts, reaction.emoji
    error = str(response.get("error") or "")
    outcome = EgressOutcome.from_response(EgressKind.REACTION, response)
    if outcome is EgressOutcome.POSTED:
        record_reaction_claim(channel=channel, ts=ts, emoji=emoji, target_url=target_url)
    elif outcome is EgressOutcome.UNCHANGED:
        if holders_of(emoji) is Holders.ONLY_ME:
            unplaced = "" if reacts_as_bot(messaging, channel) else "already there under the person's account"
            record_reaction_claim(channel=channel, ts=ts, emoji=emoji, target_url=target_url, unplaced=unplaced)
    else:
        ReactionRefusal(channel, ts, emoji).record_permanent_refusal(error, target_url=target_url)
    return outcome


def _held_or_settled(reaction: OwnReaction, target_url: str) -> bool:
    """The gate still holds *reaction*, or the ledger settled it; a hold the gate dropped is taken back first."""
    if gate_still_holds(reaction, target=target_url, action=_review_done_action(reaction.emoji)):
        return True
    lift_gate_hold(reaction)
    return reaction_claim_recorded(channel=reaction.channel, ts=reaction.ts, emoji=reaction.emoji)


def _review_done_action(emoji: str) -> str:
    return f"{REVIEW_DONE_REACTION_PREFIX}{emoji}"


def _log_missing_message(slug: str, pr_id: int) -> None:
    """Say once per merge request that it has no Slack request message; later ticks log at DEBUG."""
    level = logging.DEBUG if (slug, pr_id) in _missing_message_logged else logging.INFO
    _missing_message_logged.add((slug, pr_id))
    logger.log(
        level,
        "emit_review_done_reactions: no reaction for %s#%s: no review-request message is tracked for it",
        slug,
        pr_id,
    )


def forget_missing_message_logs() -> None:
    """Reset the once-per-merge-request memo of :func:`_log_missing_message`."""
    _missing_message_logged.clear()


def _warn_once_per_message(channel: str, ts: str, failure: str, message: str, *args: object) -> None:
    key = f"review-done-reaction:{failure}:{channel}:{ts}"
    warn_throttled(logger, key, message, *args, window_seconds=_REPEAT_WARN_SECONDS)


def _egress_react(
    egress: OnBehalfSlackEgress,
    message: tuple[str, str, str],
    emoji: str,
    *,
    receipt: bool,
) -> RawAPIDict:
    """React via the gated egress on *message* (``channel, ts, mr_url``); ``{}`` when no Slack answer came back.

    A transport error never crashes the caller (a review verdict is recorded regardless of the Slack signal). A
    BLOCK verdict propagates as :class:`OnBehalfPostBlockedError` for the caller to surface.
    """
    channel, ts, target_url = message
    try:
        response = egress.react(
            channel=channel,
            ts=ts,
            emoji=emoji,
            target=target_url,
            action=_review_done_action(emoji),
            destination=f"review-request for {target_url}",
            artifact_url=target_url,
            summary=f":{emoji}: review-DONE reaction",
            receipt=receipt,
            own_reaction=True,
        )
    except OnBehalfPostBlockedError:
        raise
    except Exception as exc:  # noqa: BLE001 — a Slack failure must not break verdict recording.
        kind = type(exc).__name__
        _warn_once_per_message(
            channel,
            ts,
            f"react:{kind}",
            "emit_review_done_reactions: react failed for %s/%s :%s:: %s: %s",
            channel,
            ts,
            emoji,
            kind,
            exc,
        )
        return {}
    if not isinstance(response, dict):
        logger.warning("emit_review_done_reactions: no Slack answer for :%s: on %s/%s", emoji, channel, ts)
        return {}
    return response


def _slack_message_for_pr(slug: str, pr_id: int) -> tuple[str, str, str] | None:
    """The first review-request message naming ``(slug, pr_id)``, or ``None`` when no message names it."""
    if not slug or not pr_id:
        return None
    try:
        return next(iter(review_request_messages(slug, pr_id)), None)
    except Exception:
        logger.exception("emit_review_done_reactions: review-request message lookup failed for %s#%s", slug, pr_id)
    return None


__all__ = [
    "REVIEW_ACK_WINDOW_HOURS",
    "REVIEW_DONE_EMOJIS",
    "emit_review_done_reactions",
    "forget_missing_message_logs",
    "retire_stale_review_done_reactions",
    "settle_reaction_claim",
    "withdraw_own_reaction",
]
