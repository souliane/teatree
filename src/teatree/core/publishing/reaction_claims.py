"""What a Slack reaction tells people, what has to back it, and whether the message already says it.

Every path that sends ``reactions.add`` goes through one wire function that asks :func:`judge_reaction` and
:func:`already_said` first (pinned by ``tests/conformance/test_every_slack_reaction_is_judged.py``). The message a
reaction lands on decides how people read it: ``:eyes:`` on a review request is the factory's "reviewed", on anything
else it is "seen". A name the table does not know is never sent. A reviewed, commented or approved reading goes out
only when the review flow (``docs/blueprint/review-flow.md``) says it is true of every merge request the message names,
at the head the forge shows.
"""

import datetime as dt
import logging
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from functools import partial
from urllib.parse import urlparse

from django.db import DatabaseError, transaction

from teatree.core.backend_protocols import MessagingBackend
from teatree.core.modelkit.advisory_lock import advisory_transaction_lock
from teatree.core.models import (
    OutboundClaim,
    PendingChatInjection,
    PullRequest,
    ReviewRequestPost,
    ReviewVerdict,
    ScannedBroadcast,
)
from teatree.core.on_behalf_gate_recorded import OnBehalfPostBlockedError, on_behalf_block_message
from teatree.core.publishing.forge_head import ForgeHeadUnreadableError, read_forge_head
from teatree.core.publishing.own_message_egress import OwnReaction
from teatree.core.review.review_flow import CHECK, EYES, QUESTION, ReviewState, true_of_message
from teatree.core.review.review_flow_state import review_decision, reviewed_at_head_by
from teatree.loop.owner_identity import OwnerAuthorship
from teatree.on_behalf_gate import OnBehalfContext
from teatree.slack_reactors import reactors
from teatree.types import APPROVAL_CHECK_EMOJI, WRITE_REFUSED_FOR_GOOD, RawAPIDict
from teatree.utils.url_slug import SlackPermalink, pr_ref_from_url

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ReactionRefusal:
    channel: str
    ts: str
    emoji: str

    _prefix = "refused: "

    @property
    def _key(self) -> str:
        return OutboundClaim.reaction_key(self.channel, self.ts, normalize_emoji(self.emoji))

    def record_permanent_refusal(self, error: str, *, target_url: str = "") -> None:
        if error not in WRITE_REFUSED_FOR_GOOD:
            return
        try:
            with transaction.atomic():
                advisory_transaction_lock(self._key)
                if not self.recorded_error():
                    OutboundClaim.objects.record_reaction_unplaced(
                        channel=self.channel,
                        ts=self.ts,
                        emoji=normalize_emoji(self.emoji),
                        reason=f"{self._prefix}{error}",
                        target_url=target_url,
                    )
                if target_url:
                    OutboundClaim.objects.filter(idempotency_key=self._key, target_url="").update(target_url=target_url)
        except DatabaseError:
            logger.exception("Could not record the reaction refusal for %s/%s", self.channel, self.ts)

    def recorded_error(self) -> str:
        reason = (
            OutboundClaim.objects.filter(
                idempotency_key=self._key,
                undone_at__isnull=True,
                drift_detected=True,
                drift_reason__startswith=self._prefix,
            )
            .values_list("drift_reason", flat=True)
            .first()
        )
        return reason.removeprefix(self._prefix) if reason else ""

    def recorded_response(self) -> RawAPIDict:
        error = self.recorded_error()
        return {"ok": False, "error": error, "recorded_refusal": True} if error else {}


@dataclass(frozen=True, slots=True)
class ReviewRootAuthor:
    read: Callable[[], RawAPIDict]
    judge: Callable[[RawAPIDict], bool | None]

    @classmethod
    def from_backend(cls, backend: MessagingBackend, channel: str, ts: str) -> "ReviewRootAuthor":
        return cls.of(lambda: backend.fetch_message(channel=channel, ts=ts), backend)

    @classmethod
    def of(cls, read: Callable[[], RawAPIDict], backend: object) -> "ReviewRootAuthor":
        return cls(read, partial(OwnerAuthorship.judge_for, backend=backend))

    @classmethod
    def with_owner_id(cls, read: Callable[[], RawAPIDict], owner_id: str) -> "ReviewRootAuthor":
        return cls(read, partial(OwnerAuthorship.judge, owner_user_id=owner_id))

    def is_owner(self) -> bool | None:
        try:
            return self.judge(self.read())
        except Exception:
            logger.warning("Cannot read the review request author", exc_info=True)
        return None


class ReactionMeaning(StrEnum):
    SEEN = "seen"
    WORKING = "working"
    NOTED = "noted"
    DONE = "done"
    STOPPED = "stopped"
    SWITCHED = "switched"
    REVIEWED = "reviewed"
    COMMENTED = "commented"
    APPROVED = "approved"
    MERGED = "merged"
    REWORK = "rework"


class Holders(StrEnum):
    """Whose reaction already says it: anyone's for a mirror of a shared fact, only ours for our own claim."""

    ANYONE = "anyone"
    ONLY_ME = "only_me"


@dataclass(frozen=True, slots=True)
class _Readings:
    on_merge_request: ReactionMeaning | None
    on_received_message: ReactionMeaning | None
    elsewhere: ReactionMeaning | None
    holders: Holders

    @property
    def uniform(self) -> bool:
        return self.on_merge_request == self.on_received_message == self.elsewhere

    def on(self, *, names_merge_requests: bool, received: bool) -> ReactionMeaning | None:
        if names_merge_requests:
            return self.on_merge_request
        return self.on_received_message if received else self.elsewhere


def _always(meaning: ReactionMeaning, holders: Holders) -> _Readings:
    return _Readings(meaning, meaning, meaning, holders)


_M = ReactionMeaning
_ANYONE, _ONLY_ME = Holders.ANYONE, Holders.ONLY_ME
_APPROVAL = _always(_M.APPROVED, _ANYONE)

#: Every emoji the factory may send; ``None`` means it has no meaning on that kind of message and is not sent there.
REACTION_MEANINGS: Mapping[str, _Readings] = {
    #                       on a merge request  on a received message  elsewhere  already said when held by
    "eyes": _Readings(_M.REVIEWED, _M.SEEN, _M.SEEN, _ONLY_ME),
    "question": _Readings(_M.COMMENTED, None, None, _ONLY_ME),
    "hammer_and_wrench": _always(_M.WORKING, _ONLY_ME),
    "pray": _always(_M.NOTED, _ONLY_ME),
    APPROVAL_CHECK_EMOJI: _Readings(_M.APPROVED, _M.DONE, _M.APPROVED, _ANYONE),
    "heavy_check_mark": _APPROVAL,
    "+1": _APPROVAL,
    "approved": _APPROVAL,
    "octagonal_sign": _always(_M.STOPPED, _ONLY_ME),
    "zap": _always(_M.SWITCHED, _ONLY_ME),
    "sleeping": _always(_M.SWITCHED, _ONLY_ME),
    "merge": _always(_M.MERGED, _ANYONE),
    "tada": _always(_M.MERGED, _ANYONE),
    "arrows_counterclockwise": _always(_M.REWORK, _ANYONE),
}
#: The review-flow reaction each claim about a merge request stands for; the flow says whether it is true.
FLOW_REACTION: Mapping[ReactionMeaning, str] = {_M.REVIEWED: EYES, _M.COMMENTED: QUESTION, _M.APPROVED: CHECK}
#: What a finished review says on its request message.
REVIEW_DONE_MEANINGS = frozenset({_M.REVIEWED, _M.COMMENTED})
SLACK_ALIASES: Mapping[str, str] = {"thumbsup": "+1"}

_ACKNOWLEDGEMENTS = frozenset({_M.SEEN, _M.WORKING})
_SKIN_TONE = re.compile(r"::skin-tone-\d+$")


def normalize_emoji(name: str) -> str:
    bare = _SKIN_TONE.sub("", name.strip().strip(":").casefold())
    return SLACK_ALIASES.get(bare, bare)


def already_said(emoji: str, message: RawAPIDict, own_ids: Iterable[str], *, channel: str, ts: str) -> bool:
    """Whether *message* already says it: a shared fact by anyone's reaction of that meaning, our claim by *own_ids*."""
    name = normalize_emoji(emoji)
    readings = REACTION_MEANINGS.get(name)
    if readings is None or readings.holders is not Holders.ANYONE:
        return said_by(name, message, own_ids)
    return bool(reactors(message, name)) or _said_alike(name, readings, message, channel=channel, ts=ts)


def said_by(emoji: str, message: RawAPIDict, own_ids: Iterable[str]) -> bool:
    """Whether one of *own_ids* already reacted *emoji* on *message*: the test of a claim only our reaction makes."""
    return not reactors(message, normalize_emoji(emoji)).isdisjoint(user_id for user_id in own_ids if user_id)


def _said_alike(name: str, readings: _Readings, message: RawAPIDict, *, channel: str, ts: str) -> bool:
    others = [
        other
        for other, alike in REACTION_MEANINGS.items()
        if other != name and alike.holders is Holders.ANYONE and reactors(message, other)
    ]
    if not others:
        return False
    names_merge_requests = bool(merge_requests_on(channel, ts))
    received = not names_merge_requests and _received(channel, ts)
    meaning = readings.on(names_merge_requests=names_merge_requests, received=received)
    return meaning is not None and any(
        REACTION_MEANINGS[other].on(names_merge_requests=names_merge_requests, received=received) == meaning
        for other in others
    )


def holders_of(emoji: str) -> Holders:
    readings = REACTION_MEANINGS.get(normalize_emoji(emoji))
    return Holders.ONLY_ME if readings is None else readings.holders


class ReactionClaimRefusedError(OnBehalfPostBlockedError):
    """A reaction the factory may not send under any posture; no approval lifts it."""

    def __init__(self, *, channel: str, ts: str, emoji: str, reason: str) -> None:
        self.target = channel
        self.action = f"slack_reaction:{emoji}"
        self.cause = reason
        RuntimeError.__init__(self, f"reaction refused: :{emoji}: on {channel}/{ts} — {reason}.")


@dataclass(frozen=True, slots=True)
class ReactionJudgement:
    channel: str
    ts: str
    emoji: str
    meaning: ReactionMeaning | None = None
    refusal: str = ""
    acknowledges_known_message: bool = False
    #: The forge was read and says the claim is not true at the merge request's head (not merely: unreadable).
    contradicted: bool = False
    #: An approval reading backed by our own approval at every head it names: our word, said only by our reaction.
    ours: bool = False

    def enforce(self) -> str:
        if self.refusal:
            raise ReactionClaimRefusedError(channel=self.channel, ts=self.ts, emoji=self.emoji, reason=self.refusal)
        return self.emoji


def judge_reaction(*, channel: str, ts: str, emoji: str, author: ReviewRootAuthor | None = None) -> ReactionJudgement:
    """What *emoji* on (*channel*, *ts*) tells people, under the name to send, and why it may not go out."""
    name = normalize_emoji(emoji)
    readings = REACTION_MEANINGS.get(name)
    if readings is None:
        return ReactionJudgement(channel, ts, name, refusal="it has no recorded meaning, so the factory never sends it")
    if readings.uniform and readings.elsewhere not in {*_ACKNOWLEDGEMENTS, *FLOW_REACTION}:
        return ReactionJudgement(channel, ts, name, readings.elsewhere)
    subjects = merge_requests_on(channel, ts)
    received = not subjects and _received(channel, ts)
    meaning = readings.on(names_merge_requests=bool(subjects), received=received)
    if meaning is None:
        return ReactionJudgement(channel, ts, name, refusal="it has no recorded meaning on this message")
    if meaning in _ACKNOWLEDGEMENTS:
        return ReactionJudgement(channel, ts, name, meaning, acknowledges_known_message=bool(subjects) or received)
    if meaning in FLOW_REACTION:
        placed_at = OutboundClaim.objects.reaction_placed_at(channel=channel, ts=ts, emoji=name)
        refusal, contradicted, ours = _unbacked(meaning, subjects, placed_at, message=(channel, ts), author=author)
        return ReactionJudgement(channel, ts, name, meaning, refusal=refusal, contradicted=contradicted, ours=ours)
    return ReactionJudgement(channel, ts, name, meaning)


def _unbacked(
    meaning: ReactionMeaning,
    subjects: list[tuple[str, str, int]],
    placed_at: dt.datetime | None,
    *,
    message: tuple[str, str],
    author: ReviewRootAuthor | None,
) -> tuple[str, bool, bool]:
    """Why the claim is not backed (and whether the forge contradicts it), and whether it is our own approval."""
    claim = f"it would read as {meaning}, but"
    if not subjects:
        return f"{claim} the message names no merge request the factory tracks", False, False
    reaction = FLOW_REACTION[meaning]
    try:
        heads = [(url, read_forge_head(url)) for url, _slug, _pr_id in subjects]
        decisions = [review_decision(url, head=head) for url, head in heads]
        # One placed for an earlier review comes off, and the review-done scanner places the new review's own.
        unmerged = [url for url, head in heads if meaning is _M.APPROVED and not head.merged]
        ownership = _own_request(unmerged, message, author) if unmerged else False
        for_an_earlier_review = (
            placed_at is not None
            and meaning in REVIEW_DONE_MEANINGS
            and not all(
                reviewed_at_head_by(url, placed_at, with_blockers=reaction == QUESTION)
                for url, _slug, _pr_id in subjects
            )
        )
    except ForgeHeadUnreadableError as unreadable:
        return f"{claim} a merge request it names could not be read from the forge ({unreadable})", False, False
    for (_url, slug, pr_id), decision in zip(subjects, decisions, strict=True):
        if reaction not in decision.reactions:
            return f"{claim} the review of {slug}#{pr_id} is {decision.state} at its current head", True, False
    if ownership is not False:
        if ownership:
            reason, contradicted = "the owner's merge request has not merged", True
        else:
            reason, contradicted = "the review request author is unreadable", False
        return f"{claim} {reason}", contradicted, False
    if reaction not in true_of_message(decisions):
        return f"{claim} every merge request it names is already approved or merged", True, False
    refusal = (
        f"{claim} it was placed for an earlier review than the one at the current head" if for_an_earlier_review else ""
    )
    ours = meaning is _M.APPROVED and all(decision.state is ReviewState.APPROVED for decision in decisions)
    return refusal, for_an_earlier_review, ours


def _own_request(urls: list[str], message: tuple[str, str], author: ReviewRootAuthor | None) -> bool | None:
    if author is not None and (own := author.is_owner()) is not None:
        return own
    if ReviewRequestPost.objects.on_message(*message).filter(mr_url__in=urls, posted_here=True).exists():
        return True
    refs = [ref for url in urls if (ref := pr_ref_from_url(url)) is not None]
    authors = [PullRequest.objects.of_request(ref).filter(ticket__role="author") for ref in refs]
    roots = [root for rows in authors for root in rows.values_list("slack_url", flat=True)]
    if any((link := SlackPermalink.parse(root)) and (link.channel, link.ts) == message for root in roots):
        return True
    return None


def forge_host(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").casefold()
    except ValueError:
        return ""


def merge_requests_on(channel: str, ts: str) -> list[tuple[str, str, int]]:
    urls = [*ReviewRequestPost.objects.on_message(channel, ts).values_list("mr_url", flat=True)]
    for mr_urls in ScannedBroadcast.objects.filter(channel=channel, slack_ts=ts).values_list("mr_urls", flat=True):
        urls.extend(url for url in mr_urls if isinstance(url, str))
    subjects: dict[tuple[str, str, int], tuple[str, str, int]] = {}
    for url in urls:
        if ref := pr_ref_from_url(url):
            subjects.setdefault((forge_host(url), ref.slug.casefold(), ref.pr_id), (url, ref.slug, ref.pr_id))
    return list(subjects.values())


def handled_here(channel: str, ts: str) -> bool:
    """A request this instance posted, or a message naming a merge request it reviewed: the only ones it ticks."""
    if ReviewRequestPost.objects.on_message(channel, ts).filter(posted_here=True).exists():
        return True
    return any(
        ReviewVerdict.objects.for_pr(slug, pr_id).exists() for _url, slug, pr_id in merge_requests_on(channel, ts)
    )


def hold_for_the_gate(reaction: OwnReaction, blocked: OnBehalfPostBlockedError, *, target_url: str = "") -> None:
    """The gate held *reaction*: recorded once, so no scan sends it until the gate would let it out.

    The judge's own refusal is not a hold: it is decided again from the facts on every scan.
    """
    if not isinstance(blocked, ReactionClaimRefusedError):
        OutboundClaim.objects.record_reaction_held(
            channel=reaction.channel, ts=reaction.ts, emoji=reaction.emoji, reason=str(blocked), target_url=target_url
        )


def held_by_the_gate(reaction: OwnReaction) -> bool:
    """Whether the ledger keeps *reaction* unsent only because the on-behalf gate held it."""
    return OutboundClaim.objects.reaction_held_by_the_gate(
        channel=reaction.channel, ts=reaction.ts, emoji=reaction.emoji
    )


def gate_still_holds(
    reaction: OwnReaction, *, target: str, action: str, context: OnBehalfContext | None = None
) -> bool:
    """Whether the gate's recorded hold on *reaction* stands: its read-only check still refuses the reaction."""
    return held_by_the_gate(reaction) and bool(on_behalf_block_message(target, action, context=context))


def lift_gate_hold(reaction: OwnReaction) -> None:
    """Take back a hold the gate no longer backs, so the reaction is sent like any other."""
    if held_by_the_gate(reaction):
        OutboundClaim.objects.mark_reaction_undone(
            channel=reaction.channel, ts=reaction.ts, emoji=reaction.emoji, by="the on-behalf gate lets it out"
        )


def _received(channel: str, ts: str) -> bool:
    return PendingChatInjection.objects.filter(channel=channel, slack_ts=ts).exists()


__all__ = [
    "FLOW_REACTION",
    "REACTION_MEANINGS",
    "REVIEW_DONE_MEANINGS",
    "SLACK_ALIASES",
    "Holders",
    "ReactionClaimRefusedError",
    "ReactionJudgement",
    "ReactionMeaning",
    "ReactionRefusal",
    "ReviewRootAuthor",
    "already_said",
    "forge_host",
    "gate_still_holds",
    "handled_here",
    "held_by_the_gate",
    "hold_for_the_gate",
    "holders_of",
    "judge_reaction",
    "lift_gate_hold",
    "merge_requests_on",
    "normalize_emoji",
    "said_by",
]
