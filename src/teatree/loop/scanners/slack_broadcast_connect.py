"""The broadcast scanner's outcome reactions: the one green-check decision, and the shared-channel limit they meet.

A Connect channel rejects the bot token; when the routed token fails too, the
scanner must fail loudly rather than drop the reaction. Carved out of
:mod:`teatree.loop.scanners.slack_broadcasts` by concern (module-health cap).
"""

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum

from teatree.core.backend_protocols import MessagingBackend
from teatree.core.colleague_actions import OUTCOME_REACTION_PREFIX
from teatree.core.modelkit.plain_sentence import shortened
from teatree.core.modelkit.question_card import MAX_LABEL_CHARS
from teatree.core.on_behalf_egress import OnBehalfPostBlockedError, OnBehalfSlackEgress
from teatree.core.publishing.own_message_egress import (
    OwnReaction,
    OwnReactionBackend,
    holds_own_reaction,
    review_request_context,
)
from teatree.core.publishing.reaction_claims import (
    ReviewRootAuthor,
    already_said,
    gate_still_holds,
    handled_here,
    held_by_the_gate,
    hold_for_the_gate,
    judge_reaction,
    lift_gate_hold,
)
from teatree.loop.review_claim_signals import reaction_claim_recorded
from teatree.loop.review_done_reactions import (
    retire_stale_review_done_reactions,
    settle_reaction_claim,
    withdraw_own_reaction,
)
from teatree.slack_mrkdwn import without_pings
from teatree.types import APPROVAL_CHECK_EMOJI, RawAPIDict
from teatree.utils.slack_links import slack_permalink

logger = logging.getLogger("teatree.loop.scanners.slack_broadcasts")


class ConnectChannelBotRestrictedError(RuntimeError):
    """Raised when a broadcast in a Slack-Connect channel cannot be reacted to.

    A Connect channel rejects the bot token, so
    :func:`teatree.backends.slack.token_policy.channel_token` already routes every
    WRITE there to the personal ``xoxp``. Reaching this error therefore means that
    routed token failed too — no user token is configured (the policy falls back to
    the rejected bot token), or the user token lacks ``reactions:write`` or
    membership of the partner channel. The scanner hard-fails rather than silently
    swallowing the dropped reaction; the error carries the channel id so callers can
    surface a single actionable message.
    """

    def __init__(self, channel: str) -> None:
        super().__init__(
            f"Slack-Connect channel {channel!r} rejected the reaction under the routed "
            "token. Provision the personal token with `t3 setup slack-user-token` and "
            "confirm it carries reactions:write and membership of the channel. "
            "Scanner is failing loudly to avoid silent drops.",
        )
        self.channel = channel


def looks_like_connect_restriction(exc: BaseException) -> bool:
    """Heuristic for the Slack-Connect restricted-reaction error shape.

    Slack returns ``not_in_channel`` / ``channel_not_found`` / ``is_ext_shared``
    for the Connect-restricted case. ``SlackBotBackend.react`` posts
    ``reactions.add`` through the transport directly rather than through
    :mod:`teatree.backends.slack.reactions`, so the typed
    :class:`~teatree.backends.slack.react_errors.SlackReactionError` never reaches
    this scanner — the error code arrives only inside a generic exception's
    message, which is what the match below reads.
    """
    message = str(exc)
    return any(token in message for token in ("not_in_channel", "channel_not_found", "is_ext_shared"))


def _outcome_summary(emoji: str, message: RawAPIDict, *, channel: str, ts: str) -> str:
    text = without_pings(str(message.get("text") or ""))
    said = shortened(text, MAX_LABEL_CHARS, whole_at=slack_permalink(channel, ts))
    return f":{emoji}: broadcast outcome: {said}" if said else f":{emoji}: broadcast outcome"


class CheckChange(StrEnum):
    ADD = "add"
    REMOVE = "remove"
    LEAVE = "leave"


def approval_check_change(approvals: Sequence[bool | None], *, linked: int) -> CheckChange:
    """On when every linked MR was read approved, off once one read says unapproved, else untouched."""
    if any(approved is False for approved in approvals):
        return CheckChange.REMOVE
    if approvals and len(approvals) == linked and all(approvals):
        return CheckChange.ADD
    return CheckChange.LEAVE


def approval_check_in_place(channel: str, ts: str, message: RawAPIDict, *, ours: bool = False) -> bool:
    """The check is on the message or settled in the ledger; one only the gate holds is still owed."""
    reaction = OwnReaction(channel, ts, APPROVAL_CHECK_EMOJI)
    recorded = reaction_claim_recorded(channel=channel, ts=ts, emoji=reaction.emoji) and not held_by_the_gate(reaction)
    return recorded or (not ours and already_said(reaction.emoji, message, (), channel=channel, ts=ts))


def approval_check_settled(channel: str, ts: str, message: RawAPIDict, *, ours: bool = False) -> bool:
    """No check is owed: one is in place or settled in the ledger, or this instance never handled the message.

    *ours*: the check would say our own approval, which another person's check on the message does not say.
    """
    return approval_check_in_place(channel, ts, message, ours=ours) or not handled_here(channel, ts)


@dataclass(frozen=True, slots=True)
class OutcomeReactor:
    backend: MessagingBackend

    def sync_approval_check(  # noqa: PLR0913  # gate-relax[complexity_suppression]: one message, what its merge requests say, and where to write.
        self, channel: str, ts: str, approvals: Sequence[bool | None], *, linked: int, message: RawAPIDict, target: str
    ) -> None:
        change = approval_check_change(approvals, linked=linked)
        ours = False
        if change is CheckChange.ADD:
            judged = judge_reaction(
                channel=channel,
                ts=ts,
                emoji=APPROVAL_CHECK_EMOJI,
                author=ReviewRootAuthor.of(lambda: message, self.backend),
            )
            ours = judged.ours
            if judged.refusal:
                change = CheckChange.REMOVE if judged.contradicted else CheckChange.LEAVE
        if change is CheckChange.ADD:
            self.post(channel, ts, message=message, target=target, ours=ours)
        elif change is CheckChange.REMOVE:
            self.withdraw(channel, ts, message=message, target=target)
        retire_stale_review_done_reactions(self.backend, channel=channel, ts=ts, message=message, target=target)

    def withdraw(self, channel: str, ts: str, *, message: RawAPIDict, target: str) -> None:
        backend, reaction = self.backend, OwnReaction(channel, ts, APPROVAL_CHECK_EMOJI)
        if isinstance(backend, OwnReactionBackend) and holds_own_reaction(backend, message, reaction):
            action = f"{OUTCOME_REACTION_PREFIX}{reaction.emoji}:removed"
            withdraw_own_reaction(backend, reaction, target=target, action=action)

    def post(self, channel: str, ts: str, *, message: RawAPIDict, target: str, ours: bool = False) -> None:
        """Place the check through the gated egress, whose wire adds nothing when anybody already put one there.

        Routes through :class:`OnBehalfSlackEgress` so the reaction is gated and audited like every other
        colleague-surface egress; a BLOCK verdict is recorded once and asked again only once the gate would let it out.
        Skips when the :class:`OutboundClaim` ledger settled it,
        the message in hand already carries a check, or this instance never handled the message;
        :func:`settle_reaction_claim` decides what the answer records.
        """
        emoji, action = APPROVAL_CHECK_EMOJI, f"{OUTCOME_REACTION_PREFIX}{APPROVAL_CHECK_EMOJI}"
        if approval_check_settled(channel, ts, message, ours=ours):
            return
        reaction, context = OwnReaction(channel, ts, emoji), review_request_context(channel, ts, target)
        if gate_still_holds(reaction, target=target, action=action, context=context):
            return
        lift_gate_hold(reaction)
        try:
            response = OnBehalfSlackEgress(self.backend).react(
                channel=channel,
                ts=ts,
                emoji=emoji,
                target=target,
                action=action,
                destination=f"broadcast channel {channel}",
                summary=_outcome_summary(emoji, message, channel=channel, ts=ts),
                context=context,
                # Slack lets only the reactor take a reaction back, and withdraw() acts as the same account.
                own_reaction=True,
            )
        except OnBehalfPostBlockedError as blocked:
            logger.info("SlackBroadcastsScanner: outcome reaction gated on %s/%s: %s", channel, ts, blocked)
            hold_for_the_gate(reaction, blocked, target_url=target)
            return
        except ConnectChannelBotRestrictedError:
            raise
        except Exception as exc:
            if looks_like_connect_restriction(exc):
                raise ConnectChannelBotRestrictedError(channel) from exc
            logger.exception("Failed to react :%s: on %s/%s", emoji, channel, ts)
            return
        settle_reaction_claim(self.backend, response, reaction)


__all__ = [
    "CheckChange",
    "ConnectChannelBotRestrictedError",
    "OutcomeReactor",
    "approval_check_change",
    "approval_check_in_place",
    "approval_check_settled",
    "looks_like_connect_restriction",
]
