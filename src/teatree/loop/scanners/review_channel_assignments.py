"""Merge requests a review channel's bot hands to the instance's person inside the request's thread.

The link is in the thread's first message; the overlay reads which one a bot reply names.
"""

import logging
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import timedelta

from django.utils import timezone

from teatree.backends import loader
from teatree.backends.slack.bot import SlackBotBackend
from teatree.backends.slack.bot_errors import SlackReadRefusedError
from teatree.core.models import ReviewAssignment, ReviewIntent, ScanCursor
from teatree.core.review.review_route import mr_url_is_reviewed_by_factory
from teatree.loop.owner_identity import mentioned_user_ids
from teatree.loop.review_claim_signals import review_loop_enabled
from teatree.loop.scanners.base import ChannelIds, ScanSignal, channel_ids
from teatree.loop.scanners.slack_review_intent import review_intent_signal
from teatree.pickup_window import PICKUP_DAYS
from teatree.types import RawAPIDict, ts_seconds
from teatree.url_classify import find_pr_urls

logger = logging.getLogger(__name__)
_HISTORY = 100


@dataclass(frozen=True, slots=True)
class ChannelAsk:
    """A review channel asking the instance's person to review a merge request, from one message.

    The review bot's hand-over and a colleague's message naming the person are both this ask, recorded like the
    forge's own request, so the standing review rules apply to them as to a forge reviewer request.
    """

    user_id: str
    channel: str
    slack_ts: str
    overlay: str = ""

    def intent(self, url: str) -> ReviewIntent | None:
        # A recorded row is listed as waiting on the person, so a finished merge request gets none.
        if mr_url_is_reviewed_by_factory(url, overlay_name=self.overlay) or loader.pr_is_merged_or_closed(url):
            return None
        trigger = ReviewAssignment.Trigger.ASSIGNED
        return ReviewIntent(url, self.user_id, self.channel, self.slack_ts, trigger, overlay=self.overlay)


@dataclass(frozen=True, slots=True)
class ReviewChannelAssignmentScanner:
    """Its own job, so a failed channel read cannot drop signals another Slack scanner already drained."""

    backend: SlackBotBackend
    channels: ChannelIds
    link_of: Callable[[RawAPIDict, Sequence[str]], str]
    overlay: str = ""
    name: str = "review_channel_assignments"

    def scan(self) -> list[ScanSignal]:
        # Not read while the review loop is stopped: a recorded row is never dispatched a second time.
        if not review_loop_enabled():
            return []
        oldest = (timezone.now() - timedelta(days=PICKUP_DAYS)).timestamp()
        channels = channel_ids(self.channels)
        intents = (intent for channel in channels for intent in self._channel_intents(channel, oldest=oldest))
        rows = (ReviewAssignment.record(intent) for intent in intents)
        return [review_intent_signal(row, overlay=self.overlay) for row in rows if row is not None]

    def _channel_intents(self, channel: str, *, oldest: float) -> Iterator[ReviewIntent]:
        scope = f"handovers:{channel}"
        read_to = ts_seconds(ScanCursor.objects.last_read(scope))
        newest, complete = read_to, True
        for root in self.backend.fetch_channel_history(channel=channel, limit=_HISTORY):
            latest = ts_seconds(root.get("latest_reply"))
            if latest <= max(read_to, oldest) or not (urls := find_pr_urls(str(root.get("text", "")))):
                continue
            try:
                replies = self.backend.fetch_thread_replies(channel=channel, thread_ts=str(root["ts"]))
            except SlackReadRefusedError:
                logger.warning("Review hand-overs: a thread in %s is read again next time", channel, exc_info=True)
                complete = False
                continue
            for reply in replies:
                url = self._handed_over(reply, urls, oldest=oldest)
                ask = ChannelAsk(self.backend.user_id, channel, str(reply["ts"]), self.overlay)
                if url and (intent := ask.intent(url)) is not None:
                    yield intent
            newest = max(newest, latest)
        # Reached only once the caller took every intent, so one it could not record is read again.
        if complete and newest > read_to:
            ScanCursor.objects.read(scope, f"{newest:.6f}")

    def _handed_over(self, reply: RawAPIDict, urls: list[str], *, oldest: float) -> str:
        """The thread's link a recent reply hands to the person, or ``""``."""
        if ts_seconds(reply.get("ts")) < oldest:
            return ""
        if self.backend.user_id not in mentioned_user_ids(str(reply.get("text", ""))):
            return ""
        return self.link_of(reply, urls)
