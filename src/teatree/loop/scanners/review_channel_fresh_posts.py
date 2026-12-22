"""A new review-channel post is seen within the inbox loop's minute, before a colleague's reaction can beat it.

The review loop's full pass reads every recent post every 15 minutes; this pass reads one short page per channel and
hands each post it has not seen to that same scanner's handler, so the start decision is taken in one place. A post is
seen once a pass of its channel read every post it was handed and none failed: a cut pass offers them again the next
minute, and a post that fails is offered again until its tries are spent, then left to the full pass. The full pass
keeps re-reading every post.
"""

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import ClassVar

from teatree.core.backend_protocols import MessagingBackend
from teatree.core.models import ScanCursor, ScannedBroadcast
from teatree.loop.review_claim_signals import review_loop_enabled
from teatree.loop.scanners.base import ChannelIds, ScanSignal, channel_ids
from teatree.loop.scanners.slack_broadcasts import ChannelHistoryFetcher, SlackBroadcastsScanner
from teatree.types import RawAPIDict

logger = logging.getLogger(__name__)

#: Its own resume scope, so a fresh pass never moves or clears the full pass's place in a channel.
FRESH_CURSOR_PREFIX = "fresh:"
_SEEN_PREFIX = "fresh-seen:"
_TRIES_PREFIX = "fresh-tries:"


def _slack_ts(message: RawAPIDict) -> Decimal | None:
    try:
        return Decimal(str(message.get("ts")))
    except InvalidOperation:
        return None


@dataclass(slots=True)
class FreshPostsFetcher:
    """The posts newer than the newest one a finished pass handled and not yet recorded, newest first."""

    backend: MessagingBackend
    limit: int = 15
    tries: int = 3

    def __call__(self, *, channel: str) -> list[RawAPIDict]:
        page = self.backend.fetch_channel_history(channel=channel, limit=self.limit)
        dated = [(ts, message) for message in page if (ts := _slack_ts(message)) is not None]
        if not dated:
            return []
        after = _seen_until(channel)
        recorded = set(
            ScannedBroadcast.objects.filter(
                channel=channel, slack_ts__in=[message["ts"] for _ts, message in dated]
            ).values_list("slack_ts", flat=True)
        )
        return [message for ts, message in dated if ts > after and message["ts"] not in recorded]

    def tries_spent(self, channel: str, failed: frozenset[str]) -> bool:
        """Count one more failed try of each post in *failed*: whether each has now used all its tries.

        A post whose tries are spent waits for the review loop's full pass, said once in the log.
        """
        spent = True
        for ts in sorted(failed):
            scope = f"{_TRIES_PREFIX}{channel}:{ts}"
            tried = int(ScanCursor.objects.last_read(scope) or 0) + 1
            ScanCursor.objects.read(scope, str(tried))
            if tried == self.tries:
                logger.warning(
                    "review post %s in %s failed %d times; the review loop's full pass takes it", ts, channel, tried
                )
            spent = spent and tried >= self.tries
        return spent

    @staticmethod
    def mark_seen(channel: str, posts: Sequence[RawAPIDict]) -> None:
        """Move *channel*'s mark up to the newest of *posts*, a pass having handled them all; never back."""
        newest = max((ts for post in posts if (ts := _slack_ts(post)) is not None), default=None)
        if newest is not None and newest > _seen_until(channel):
            ScanCursor.objects.read(f"{_SEEN_PREFIX}{channel}", str(newest))
        ScanCursor.objects.finish_under(f"{_TRIES_PREFIX}{channel}:")


def _seen_until(channel: str) -> Decimal:
    stored = ScanCursor.objects.last_read(f"{_SEEN_PREFIX}{channel}")
    return Decimal(stored) if stored else Decimal(-1)


type BroadcastsFor = Callable[[ChannelHistoryFetcher], SlackBroadcastsScanner]


@dataclass(slots=True)
class FreshReviewPostsScanner:
    """The review channels' new posts, each read once on the minute, through the review loop's own broadcast handler.

    A minute with no new post reads one Slack page per channel and nothing else; the broadcast scanner, whose
    identities come from the forge, is built only for a minute that brought one.
    """

    channels: ChannelIds
    fetch: FreshPostsFetcher
    broadcasts_for: BroadcastsFor
    colleague_action: ClassVar[str] = SlackBroadcastsScanner.colleague_action
    name: str = field(default="review_channel_fresh_posts", init=False)

    def scan(self) -> list[ScanSignal]:
        if not review_loop_enabled():
            return []
        fresh = {channel: posts for channel in channel_ids(self.channels) if (posts := self.fetch(channel=channel))}
        if not fresh:
            return []

        def fresh_posts(*, channel: str) -> Sequence[RawAPIDict]:
            return fresh.get(channel, [])

        broadcasts = self.broadcasts_for(fresh_posts)
        signals = broadcasts.scan()
        for channel, posts in fresh.items():
            if broadcasts.read_through(channel) and self.fetch.tries_spent(channel, broadcasts.failed_posts(channel)):
                self.fetch.mark_seen(channel, posts)
        return signals


__all__ = ["FRESH_CURSOR_PREFIX", "FreshPostsFetcher", "FreshReviewPostsScanner"]
