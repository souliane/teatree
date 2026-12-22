"""The one way a message reaches a review channel, and the rules it keeps.

The rule: a reminder waits Fibonacci days 1, 2, 3, 5, 8, 13, 21, 34, ... from the previous
one; a person who reacted to or replied in the review thread, or reviewed the merge request on the forge, is the
one pinged; with nobody engaged the review group is. Every message to a review channel goes through :func:`send`,
which refuses:

- a broadcast mention (``@here``, ``@channel``, ``@everyone``);
- a person named who is not in ``ReviewChannelMessage.engaged`` (:func:`engaged_slack_ids`), and anyone named
  in the review request itself, except the configured request recipient at the start of a request or re-request;
- a second message from the factory or owner within :data:`QUIET_WINDOW`, with a shorter first wait for expedited work;
- a reminder before the shared :func:`reminder_schedule` is due.

The Slack wire calls :func:`check_wire` beside the admin-channel contract, so a review-channel post that
:func:`send` did not sanction never leaves, whichever command or agent made it.
"""

import datetime as dt
import logging
import re
from collections.abc import Callable, Iterable
from contextvars import ContextVar
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, cast

from django.apps import apps
from django.utils import timezone

from teatree.core.backend_protocols import CodeHostBackend, MessagingBackend
from teatree.core.modelkit.due_date import due_now_urls
from teatree.core.modelkit.fibonacci import fibonacci_step
from teatree.core.notify_targets import resolve_user_id
from teatree.core.on_behalf_gate_recorded import OnBehalfPostBlockedError
from teatree.core.overlay_loader import get_all_overlays
from teatree.core.review.nag_owed import ReviewActivityUnreadableError, forge_current_approvers, forge_reviewers
from teatree.core.review.review_request_text import request_prefix, request_recipient
from teatree.core.review.review_route import review_channels_of
from teatree.loop.owner_identity import mentioned_user_ids
from teatree.types import RawAPIDict, ts_seconds
from teatree.utils.url_slug import pr_ref_from_url

if TYPE_CHECKING:
    from teatree.core.models import ReviewRequestPost
    from teatree.core.review.mr_triage import RepoOwner

logger = logging.getLogger(__name__)

#: At most one message from the factory or the owner per thread in this window. Rolling, not a calendar day:
#: it refuses everything a same-day rule refuses, and a little more.
QUIET_WINDOW = dt.timedelta(hours=24)
#: Slow-review repositories only: once the next gap would reach this, the owner is asked about the merge request
#: instead. Other reminders continue without a ceiling.
PATIENT_OWNER_CARD_GAP = dt.timedelta(days=30)
#: The signal a caller emits when this rule holds its post: routine and quiet, never a page.
HELD_SIGNAL = "review_channel.held"
#: The base of the slower schedule where the overlay names none (``OverlayConfig.slow_review_base_days``).
SLOW_REVIEW_BASE_DAYS = 7
_EXPEDITED_FIRST_GAP = dt.timedelta(hours=12)
_BROADCAST = re.compile(r"<!(?:here|channel|everyone)(?:\|[^>]*)?>")
_ANY_MENTION = re.compile(r"<(?:@|!subteam\^|!here|!channel|!everyone)[^>]*>")


class Kind(StrEnum):
    REQUEST = "request"
    REMINDER = "reminder"
    FOLLOW_UP = "follow_up"


def reask_gap(
    nag_count: int, *, patient: bool = False, expedited: bool = False, base_days: int = SLOW_REVIEW_BASE_DAYS
) -> dt.timedelta:
    """The wait before the reminder after *nag_count* earlier ones: 1, 2, 3, 5, 8, 13, 21, 34 ... days.

    A slow-review repository (*patient*) keeps the slower schedule, a multiple of *base_days*.
    """
    if nag_count == 0 and expedited:
        return _EXPEDITED_FIRST_GAP
    if patient:
        return min(_patient_gap(nag_count, base_days), PATIENT_OWNER_CARD_GAP)
    return dt.timedelta(days=fibonacci_step(nag_count + 1))


def reask_exhausted(nag_count: int, *, patient: bool = False, base_days: int = SLOW_REVIEW_BASE_DAYS) -> bool:
    """Whether the owner is asked instead of a reminder: slow-review repositories only."""
    return patient and _patient_gap(nag_count, base_days) >= PATIENT_OWNER_CARD_GAP


def _patient_gap(nag_count: int, base_days: int) -> dt.timedelta:
    return dt.timedelta(days=base_days * fibonacci_step(nag_count))


def _slow_base_days(post: "ReviewRequestPost") -> int:
    overlay = get_all_overlays().get(post.overlay or "")
    return overlay.config.slow_review_base_days if overlay is not None else SLOW_REVIEW_BASE_DAYS


@dataclass(frozen=True, slots=True)
class ReminderSchedule:
    interval: dt.timedelta
    due_at: dt.datetime
    exhausted: bool


def reminder_schedule(
    posts: "Iterable[ReviewRequestPost]",
    *,
    repo_owner: "Callable[[str], RepoOwner] | None" = None,
    expedited: frozenset[str] | None = None,
) -> ReminderSchedule:
    rows = tuple(posts)
    if expedited is None:
        expedited = due_now_urls(post.mr_url for post in rows if not post.nag_count)
    waits = [(post, _patient_repo(post, repo_owner), _slow_base_days(post)) for post in rows]
    gap = max(
        reask_gap(post.nag_count, patient=patient, expedited=post.mr_url in expedited, base_days=base)
        for post, patient, base in waits
    )
    last_ping = max(_last_review_ping(post) for post in rows)
    exhausted = any(reask_exhausted(post.nag_count, patient=patient, base_days=base) for post, patient, base in waits)
    after_root = dt.timedelta.resolution if all(post.last_nag_at is None for post in rows) else dt.timedelta()
    return ReminderSchedule(gap, last_ping + gap + after_root, exhausted)


def _patient_repo(post: "ReviewRequestPost", repo_owner: "Callable[[str], RepoOwner] | None") -> bool:
    if repo_owner is None:
        overlay = get_all_overlays().get(post.overlay or "")
        if overlay is None:
            return False
        repo_owner = overlay.repo_owner_for_slug
    ref = pr_ref_from_url(post.mr_url)
    return repo_owner(ref.slug if ref else "").patient


def _last_review_ping(post: "ReviewRequestPost") -> dt.datetime:
    root = _ts_time(post.slack_thread_ts) or post.created_at
    last_reminder = _ts_time(post.last_nag_reply_ts) or post.last_nag_at
    return max(root, last_reminder) if last_reminder is not None else root


@dataclass(frozen=True, slots=True)
class ReviewChannelMessage:
    kind: Kind
    channel: str
    text: str
    mr_urls: tuple[str, ...]
    thread_ts: str = ""
    #: :func:`engaged_slack_ids` for these merge requests and this thread: the only people who may be named.
    engaged: frozenset[str] = frozenset()
    schedule: ReminderSchedule | None = None
    requester_slack_id: str = ""
    overlay: str = ""


class ReviewChannelRefusedError(OnBehalfPostBlockedError):
    """A review-channel message broke the admin's rule; nothing was posted."""

    def __init__(self, channel: str, reason: str) -> None:
        self.target = channel
        self.action = "review_channel"
        self.cause = reason
        RuntimeError.__init__(self, f"review channel {channel}: refused, {reason}")


class ReviewExclusionUnreadableError(ReviewChannelRefusedError):
    """The Slack directory could not identify someone who must be excluded."""


@dataclass(frozen=True, slots=True)
class _Sanction:
    channel: str
    thread_ts: str
    mentions: frozenset[str]


_SANCTIONED: ContextVar[_Sanction | None] = ContextVar("review_channel_sanction", default=None)


def send(
    message: ReviewChannelMessage,
    *,
    messaging: MessagingBackend,
    publish: Callable[[], RawAPIDict],
    now: dt.datetime | None = None,
) -> RawAPIDict:
    """Run *publish* (the caller's gated post of *message*) only when *message* keeps every rule."""
    reason = refusal(message, messaging=messaging, now=now or timezone.now())
    if reason:
        logger.warning("review channel: refused a %s for %s: %s", message.kind, message.mr_urls, reason)
        raise ReviewChannelRefusedError(message.channel, reason)
    sanction = _Sanction(message.channel, message.thread_ts, frozenset(mentioned_user_ids(message.text)))
    token = _SANCTIONED.set(sanction)
    try:
        return publish()
    finally:
        _SANCTIONED.reset(token)


def refusal(
    message: ReviewChannelMessage,
    *,
    messaging: MessagingBackend,
    now: dt.datetime,
) -> str:
    """Why *message* may not be posted, or ``""``."""
    if _BROADCAST.search(message.text):
        return "a broadcast mention reaches people who are not reviewing"
    if (message.kind is Kind.REQUEST) == bool(message.thread_ts):
        return "a review request opens a thread, and every other message replies in one"
    text = message.text
    if message.kind in {Kind.REQUEST, Kind.FOLLOW_UP}:
        text = text.removeprefix(request_prefix(message.overlay))
    named = mentioned_user_ids(text)
    if message.kind is Kind.REQUEST:
        return "a review request names nobody" if named else ""
    if request_recipient(message.overlay) in named:
        return "the configured request recipient can only be mentioned at the start of a request"
    if strangers := named - message.engaged:
        return f"names {sorted(strangers)}, who did not react, reply or review"
    return _thread_refusal(message, messaging=messaging, now=now)


def engaged_slack_ids(
    *,
    messaging: MessagingBackend,
    host: CodeHostBackend | None,
    post: "ReviewRequestPost",
    mr_urls: Iterable[str] | None = None,
) -> frozenset[str]:
    """Who reacted or replied in the thread, or reviewed one of its merge requests on the forge.

    Never the factory, the owner, a merge request's author, or a colleague whose approval stands (their review is
    finished). The configured request recipient is addressed separately. A Slack id counts only when the
    directory knows it as an active, non-bot, non-guest member, so the factory's bot and Slackbot drop out there.
    """
    urls = (post.mr_url,) if mr_urls is None else tuple(mr_urls)
    channel = post.slack_channel_id
    people = set(_thread_participants(messaging, channel=channel, thread_ts=post.slack_thread_ts))
    try:
        forge = _forge_people(host, urls)
    except Exception as exc:
        raise ReviewChannelRefusedError(channel, "the reviewer exclusions are unreadable on the forge") from exc
    people.update(forge.reviewers - forge.approvers)
    if not people and not forge.approvers:
        return frozenset()
    finished = forge.authors | forge.approvers
    try:
        identities = {login: messaging.resolve_unique_active_user_id(login) for login in sorted(finished)}
    except Exception as exc:
        raise ReviewExclusionUnreadableError(
            channel, "a reviewer exclusion is unreadable in the Slack directory"
        ) from exc
    if any(not identities[login] for login in forge.approvers):
        raise ReviewExclusionUnreadableError(channel, "a current approver has no unique active Slack identity")
    excluded = {_owner_slack_id(), request_recipient(post.overlay or ""), *identities.values()}
    return frozenset(slack_id for person in people if (slack_id := _slack_id(messaging, person))) - excluded


def mentions_for(engaged: frozenset[str], group: str) -> str:
    """The engaged people's mentions, else the review group's."""
    return " ".join(f"<@{slack_id}>" for slack_id in sorted(engaged)) or group


def _thread_participants(messaging: MessagingBackend, *, channel: str, thread_ts: str) -> Iterable[str]:
    try:
        replies = messaging.fetch_thread_replies(channel=channel, thread_ts=thread_ts)
    except Exception as exc:  # noqa: BLE001 — send() refuses on its own read; here an unread thread engages nobody.
        logger.warning("review channel: cannot read thread %s in %s: %s", thread_ts, channel, exc)
        return
    for reply in replies if isinstance(replies, list) else ():
        if not isinstance(reply, dict):
            continue
        if not reply.get("bot_id") and reply.get("subtype") != "bot_message" and isinstance(reply.get("user"), str):
            yield reply["user"]
        reactions = reply.get("reactions")
        for reaction in reactions if isinstance(reactions, list) else ():
            users = reaction.get("users") if isinstance(reaction, dict) else None
            yield from (user for user in users or () if isinstance(user, str) and user)


@dataclass(frozen=True, slots=True)
class _ForgePeople:
    reviewers: frozenset[str] = frozenset()
    authors: frozenset[str] = frozenset()
    approvers: frozenset[str] = frozenset()


def _forge_people(host: CodeHostBackend | None, urls: tuple[str, ...]) -> _ForgePeople:
    """Who reviewed, who wrote and whose approval stands on *urls*; an approver's review is finished."""
    if host is None:
        return _ForgePeople()
    reviewers: set[str] = set()
    authors: set[str] = set()
    approvers: set[str] = set()
    for url in urls:
        approvers.update(forge_current_approvers(url, host))
        if not (author := host.get_pr_author(pr_url=url).strip()):
            raise ReviewActivityUnreadableError(url)
        authors.add(author)
        try:
            reviewers.update(forge_reviewers(url, host))
        except Exception as exc:  # noqa: BLE001 — an unread forge names nobody from it; the thread still counts.
            logger.warning("review channel: cannot read who reviewed %s: %s", url, exc)
    return _ForgePeople(frozenset(reviewers), frozenset(authors), frozenset(approvers))


def _slack_id(messaging: MessagingBackend, person: str) -> str:
    if person == "USLACKBOT":
        return ""
    try:
        return messaging.resolve_unique_active_user_id(person)
    except Exception as exc:  # noqa: BLE001 — an unreadable directory names nobody.
        logger.warning("review channel: cannot resolve %s in the Slack directory: %s", person, exc)
        return ""


def _thread_refusal(message: ReviewChannelMessage, *, messaging: MessagingBackend, now: dt.datetime) -> str:
    try:
        replies = messaging.fetch_thread_replies(channel=message.channel, thread_ts=message.thread_ts)
    except Exception as exc:  # noqa: BLE001 — an unread thread refuses the post; it never reads as quiet.
        return f"the thread cannot be read ({exc})"
    if not isinstance(replies, list):
        return "the thread cannot be read"
    schedule = _message_schedule(message, now) if message.kind is Kind.REMINDER else None
    quiet_ends = quiet_until(replies, root=message.thread_ts, owner=message.requester_slack_id, schedule=schedule)
    if quiet_ends is not None and now < quiet_ends:
        return "the thread already has a message from us less than 24 hours ago"
    if schedule is not None:
        if schedule.exhausted:
            return "the slow-review reminder schedule is exhausted"
        if now < schedule.due_at:
            return f"the reminder is due {schedule.due_at:%Y-%m-%d %H:%M} UTC (Fibonacci cadence)"
    return ""


def _message_schedule(message: ReviewChannelMessage, now: dt.datetime) -> ReminderSchedule:
    if message.schedule is not None:
        return message.schedule
    posts = cast("type[ReviewRequestPost]", apps.get_model("core", "ReviewRequestPost"))
    rows = list(
        posts.objects.on_message(message.channel, message.thread_ts)
        .awaiting_review()
        .filter(mr_url__in=message.mr_urls)
    )
    return reminder_schedule(
        rows
        or [posts(mr_url=url, slack_thread_ts=message.thread_ts, created_at=now) for url in message.mr_urls or ("",)]
    )


def quiet_until(
    replies: list[RawAPIDict], *, root: str, owner: str = "", schedule: ReminderSchedule | None = None
) -> dt.datetime | None:
    opened_at = _ts_time(root)
    latest = max(_our_reply_times(replies, root=root, owner=owner or _owner_slack_id()), default=None)
    if opened_at is not None and (latest is None or latest < opened_at):
        latest = opened_at
    if latest is not None and (schedule is None or latest != opened_at or schedule.interval >= QUIET_WINDOW):
        return latest + QUIET_WINDOW
    return None


def _our_reply_times(replies: list[RawAPIDict], *, root: str, owner: str) -> Iterable[dt.datetime]:
    for reply in replies:
        if not isinstance(reply, dict):
            continue
        is_ours = (
            reply.get("ts") == root
            or bool(reply.get("bot_id"))
            or reply.get("subtype") == "bot_message"
            or (bool(owner) and reply.get("user") == owner)
        )
        if is_ours and (when := _ts_time(reply.get("ts"))) is not None:
            yield when


def _ts_time(ts: object) -> dt.datetime | None:
    try:
        seconds = ts_seconds(str(ts), strict=True)
        return dt.datetime.fromtimestamp(seconds, tz=dt.UTC) if seconds > 0 else None
    except (ValueError, OverflowError, OSError):
        return None


def _owner_slack_id() -> str:
    try:
        return resolve_user_id()
    except (KeyError, OSError, RuntimeError, ValueError) as exc:
        logger.warning("review channel: the owner's Slack id is unknown, only bot messages count as ours: %s", exc)
        return ""


def review_channels() -> frozenset[str]:
    """Every review channel the installed overlays post requests in or read broadcasts in, by id and by name."""
    found: set[str] = set()
    for overlay in get_all_overlays().values():
        for name, channel_id in review_channels_of(overlay):
            found.update({channel_id, name, f"#{name}"} if name else {channel_id})
    return frozenset(found - {"", "#"})


def check_wire(channel: str, text: str, *, thread_ts: str = "", edit: bool = False) -> None:
    """Refuse a review-channel post that :func:`send` did not sanction, and an edit that mentions anyone."""
    if channel not in review_channels():
        return
    if edit:
        if _ANY_MENTION.search(text):
            raise ReviewChannelRefusedError(channel, "an edit may not add a mention")
        return
    sanction = _SANCTIONED.get()
    if sanction is None or (sanction.channel, sanction.thread_ts) != (channel, thread_ts):
        raise ReviewChannelRefusedError(
            channel,
            "only the factory's review request and review nag post here (teatree.core.review.review_channel); "
            "reminders follow the Fibonacci schedule and are never posted by hand",
        )
    if _BROADCAST.search(text) or not mentioned_user_ids(text) <= sanction.mentions:
        raise ReviewChannelRefusedError(channel, "the text names someone the sanctioned message did not")


__all__ = [
    "HELD_SIGNAL",
    "PATIENT_OWNER_CARD_GAP",
    "QUIET_WINDOW",
    "Kind",
    "ReviewChannelMessage",
    "ReviewChannelRefusedError",
    "check_wire",
    "engaged_slack_ids",
    "mentions_for",
    "reask_exhausted",
    "reask_gap",
    "refusal",
    "review_channels",
    "send",
]
