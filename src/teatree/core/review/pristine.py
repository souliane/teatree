"""The pristine check of an automatic colleague review: every rule is named and every refusal carries a reason."""

from collections.abc import Callable
from enum import StrEnum
from functools import cache
from typing import TYPE_CHECKING

from teatree.config import get_effective_settings
from teatree.core.backend_protocols import CodeHostBackend, DraftState, MessagingBackend
from teatree.core.modelkit.forge_readability import head_sha_unreadable
from teatree.core.models.review_assignment import ReviewAssignment
from teatree.core.models.review_request_post import ReviewRequestPost
from teatree.core.models.review_verdict import ReviewVerdict
from teatree.core.models.scanned_broadcast import ScannedBroadcast
from teatree.core.models.ticket_review_admission import UNREADABLE_REASON
from teatree.core.review.nag_owed import ForgeReviewActivity, forge_review_activity
from teatree.core.review.review_candidate import actor_ids_complete, broadcast_claimed_by_other, not_claimants
from teatree.types import RawAPIDict
from teatree.utils.url_slug import PrRef, pr_ref_from_url

if TYPE_CHECKING:
    from teatree.core.models.ticket import Ticket


class Refusal(StrEnum):
    """Why a merge request is not pristine; the value is the line a person reads."""

    DRAFT = "draft"
    APPROVED = "approved"
    REVIEWED_BY_SOMEONE_ELSE = "reviewed by someone else"
    ALREADY_REVIEWED_AT_HEAD = "already reviewed at this head"
    REACTED_OR_REPLIED = "reacted or replied in the review-request post"
    UNREADABLE = UNREADABLE_REASON


def pristine_skip_reason(
    ticket: "Ticket", *, host: CodeHostBackend | None, messaging: Callable[[], MessagingBackend | None]
) -> str:
    """The first rule the merge request breaks, or ``""`` once every read proved it pristine: the start decision.

    Merged and closed are settled before this runs. The rules of :func:`started_review_skip_reason`, then no approval
    by a person; no note, thread or reply by anyone except its author, a bot or the owner; no reaction or reply by
    anyone except the owner, the post's author and bots on the Slack post that carries its link. A read that fails
    raises, and the caller turns that into :attr:`Refusal.UNREADABLE`.
    """
    if host is None:
        return Refusal.UNREADABLE
    return (
        started_review_skip_reason(ticket, host=host)
        or _forge_activity_refusal(ticket, host)
        or _review_request_post_refusal(ticket, messaging)
    )


def started_review_skip_reason(ticket: "Ticket", *, host: CodeHostBackend | None) -> str:
    """Why a review that already started does not run now: a draft, or a review stored for its current head.

    What people did on it since it started is never read: a started review finishes and posts.
    """
    ref = pr_ref_from_url(ticket.issue_url)
    if host is None or ref is None:
        return Refusal.UNREADABLE
    draft = host.fetch_pr_draft_state(slug=ref.slug, pr_id=ref.pr_id)
    if draft == DraftState.DRAFT:
        return Refusal.DRAFT
    if draft != DraftState.NOT_DRAFT:
        return Refusal.UNREADABLE
    return _stored_verdict_refusal(host, ref)


def _forge_activity_refusal(ticket: "Ticket", host: CodeHostBackend) -> str:
    owner = get_effective_settings(ticket.overlay or None).user_identity_aliases
    activity = forge_review_activity(ticket.issue_url, host, also_ignore=owner)
    return {
        ForgeReviewActivity.APPROVED: Refusal.APPROVED,
        ForgeReviewActivity.REVIEWED_BY_SOMEONE_ELSE: Refusal.REVIEWED_BY_SOMEONE_ELSE,
    }.get(activity, "")


def _stored_verdict_refusal(host: CodeHostBackend, ref: PrRef) -> str:
    head = host.fetch_live_head_sha(slug=ref.slug, pr_id=ref.pr_id)
    if head_sha_unreadable(head):
        raise ValueError(Refusal.UNREADABLE)
    stored = ReviewVerdict.objects.verdicts_at(slug=ref.slug, pr_id=ref.pr_id, head_sha=head)
    return Refusal.ALREADY_REVIEWED_AT_HEAD if stored else ""


def _review_request_post_refusal(ticket: "Ticket", messaging: Callable[[], MessagingBackend | None]) -> str:
    # Handed to the person in the post's thread: a reaction or reply there is about another merge request it lists.
    if ReviewAssignment.handed_over(ticket.issue_url):
        return ""
    locations = _post_locations(ticket)
    if not locations:
        return ""
    backend = messaging()
    own = None if backend is None else _own_slack_ids(backend)
    if backend is None or own is None:
        return Refusal.UNREADABLE
    for channel, ts in locations:
        if refusal := _thread_refusal(backend, channel, ts, own):
            return refusal
    return ""


def _own_slack_ids(backend: MessagingBackend) -> set[str] | None:
    """The owner's and this bot's Slack ids, or ``None`` when either cannot be read."""
    owner = getattr(backend, "user_id", "")
    identity = backend.auth_test()
    bot = identity.get("user_id")
    if not owner or not isinstance(bot, str) or not bot:
        return None
    own = {owner, bot}
    bot_id = identity.get("bot_id")
    if isinstance(bot_id, str) and bot_id:
        own.add(bot_id)
    return own


def _thread_refusal(backend: MessagingBackend, channel: str, ts: str, own: set[str]) -> str:
    # Like the nag scanner, read the whole thread once and reuse its root's
    # reactions. A second fetch_message would read the very same root again.
    replies = backend.fetch_thread_replies(channel=channel, thread_ts=ts)
    root = next((message for message in replies if message.get("ts") == ts), None)
    if root is None:
        raise ValueError(Refusal.UNREADABLE)
    count = root.get("reply_count", 0)
    if type(count) is not int or count < 0:
        return Refusal.UNREADABLE
    if _post_touched(root, replies, own, cache(backend.is_human_user)):
        return Refusal.REACTED_OR_REPLIED
    # A bounded backend walk must not pass for a complete, untouched thread.
    return Refusal.UNREADABLE if count > len(replies) - 1 else ""


def _post_locations(ticket: "Ticket") -> set[tuple[str, str]]:
    """Use both scanners' existing ledgers, including older/cross-posted broadcasts."""
    locations = set(
        ReviewRequestPost.objects.filter(mr_url=ticket.issue_url).values_list("slack_channel_id", "slack_thread_ts")
    )
    for row in ScannedBroadcast.objects.all():
        if ticket.issue_url in row.mr_urls:
            locations.add((row.channel, row.slack_ts))
    return locations


def _post_touched(root: RawAPIDict, replies: list[RawAPIDict], own: set[str], is_human: Callable[[str], bool]) -> bool:
    """Whether anyone but the owner, the post's author and bots reacted or replied; a malformed read raises first."""
    reactions = root.get("reactions", [])
    if not isinstance(reactions, list):
        raise TypeError(Refusal.UNREADABLE)
    incomplete = [_reaction_users_incomplete(reaction) for reaction in reactions]
    excluded = not_claimants(root, own)
    if broadcast_claimed_by_other({"reactions": reactions}, self_ids=excluded, is_human=is_human) or any(incomplete):
        return True
    return any(_is_human_reply(message, root, excluded, is_human) for message in replies)


def _is_human_reply(message: RawAPIDict, root: RawAPIDict, own: set[str], is_human: Callable[[str], bool]) -> bool:
    """A reply by a person other than the owner; this factory's bot and any other integration are not people."""
    if message.get("ts") == root.get("ts") or message.get("bot_id") or message.get("subtype") == "bot_message":
        return False
    user_id = message.get("user")
    if not isinstance(user_id, str) or not user_id:
        raise ValueError(Refusal.UNREADABLE)
    return user_id not in own and is_human(user_id)


def _reaction_users_incomplete(reaction: object) -> bool:
    if not isinstance(reaction, dict):
        raise TypeError(Refusal.UNREADABLE)
    users = reaction.get("users")
    if not isinstance(users, list) or not all(isinstance(user, str) and user for user in users):
        raise TypeError(Refusal.UNREADABLE)
    count = reaction.get("count", len(users))
    if type(count) is not int or count < 0:
        raise TypeError(Refusal.UNREADABLE)
    # Slack may truncate the users array even while returning the full count.
    return not actor_ids_complete(users, count)
