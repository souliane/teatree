"""Read-only sweep: the factory's review reactions that are false, and the reviews that are not on the forge yet."""

import datetime as dt
from collections.abc import Iterator
from dataclasses import dataclass

from teatree.core.merge.ci_rollup import CodeHostQuery
from teatree.core.models import MergeClear, ReviewRequestPost, ScannedBroadcast, Task, Ticket
from teatree.core.publishing.forge_head import ForgeHeadUnreadableError
from teatree.core.publishing.own_message_egress import OwnReaction, OwnReactionBackend, holds_own_reaction
from teatree.core.publishing.reaction_claims import merge_requests_on
from teatree.core.review.review_flow import REVIEW_REACTIONS, ReviewState, true_of_message
from teatree.core.review.review_flow_state import review_decision
from teatree.utils.url_slug import pr_ref_from_url

_GREEN = MergeClear.VerifyResult.GREEN


@dataclass(frozen=True, slots=True)
class SweepRow:
    channel: str
    ts: str
    merge_requests: tuple[str, ...]
    states: tuple[str, ...]
    remove: tuple[str, ...] = ()
    unread: str = ""

    @property
    def clean(self) -> bool:
        return not (self.remove or self.unread)


def sweep_review_messages(messaging: OwnReactionBackend, *, since: dt.datetime) -> list[SweepRow]:
    return [sweep_message(messaging, channel=channel, ts=ts) for channel, ts in sorted(set(_messages(since)))]


def sweep_message(messaging: OwnReactionBackend, *, channel: str, ts: str) -> SweepRow:
    """Which of the factory's review reactions on one message are false now.

    A reaction is true of a message only when it is true of every merge request the message names.
    """
    urls = tuple(url for url, _slug, _pr_id in merge_requests_on(channel, ts))
    try:
        decisions = [review_decision(url) for url in urls]
        message = messaging.reacted_message(channel=channel, ts=ts)
    except (ForgeHeadUnreadableError, OSError, RuntimeError) as unread:
        return SweepRow(channel, ts, urls, (), unread=str(unread))
    held = frozenset(
        name for name in REVIEW_REACTIONS if holds_own_reaction(messaging, message, OwnReaction(channel, ts, name))
    )
    stale = held - true_of_message(decisions)
    return SweepRow(channel, ts, urls, tuple(decision.state for decision in decisions), remove=tuple(sorted(stale)))


@dataclass(frozen=True, slots=True)
class OwedOnTheForge:
    """A reviewed merge request whose recorded review is not on the forge yet."""

    merge_request: str
    state: ReviewState


def sweep_reviewed_merge_requests(*, since: dt.datetime) -> list[OwedOnTheForge]:
    """Delivered reviews since *since* whose blockers are not on the forge, or whose clean review is not approved."""
    delivered = Ticket.objects.filter(
        role=Ticket.Role.REVIEWER,
        state=Ticket.State.REVIEW_DELIVERED,
        tasks__phase="reviewing",
        tasks__status=Task.Status.COMPLETED,
        tasks__created_at__gte=since,
    ).exclude(issue_url="")
    owed: list[OwedOnTheForge] = []
    for url in sorted(set(delivered.values_list("issue_url", flat=True))):
        ref = pr_ref_from_url(url)
        try:
            green = ref is not None and CodeHostQuery.for_ref(ref).required_checks_status() == _GREEN
            state = review_decision(url, checks_green=green).state
        except (ForgeHeadUnreadableError, OSError, RuntimeError):
            continue
        if state in {ReviewState.COMMENTS_PENDING, ReviewState.APPROVABLE}:
            owed.append(OwedOnTheForge(url, state))
    return owed


def _messages(since: dt.datetime) -> Iterator[tuple[str, str]]:
    yield from ScannedBroadcast.objects.filter(observed_at__gte=since).values_list("channel", "slack_ts")
    yield from ReviewRequestPost.objects.filter(created_at__gte=since).values_list(
        "slack_channel_id", "slack_thread_ts"
    )
