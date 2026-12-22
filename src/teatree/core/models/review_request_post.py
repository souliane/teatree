"""Audit row for bot review-request posts in the review channel.

One row per MR posted to the review channel so the nag scanner can detect
"already posted" MRs and re-ping without re-discovering the original message.

Separate from ``ticket.extra["prs"]["<url>"]["review_permalink"]``
(populated by the Slack review sync). That field is read by the sync
on every poll; this model is the *write* surface for the bot's
review-request post.
"""

import datetime as dt
from collections import defaultdict
from typing import ClassVar

from django.db import models
from django.utils import timezone

type _ThreadCoordinates = tuple[str | None, str, str]


class ReviewRequestPostQuerySet(models.QuerySet["ReviewRequestPost"]):
    def open_thread(self, post: "ReviewRequestPost") -> "ReviewRequestPostQuerySet":
        coordinates = post.thread_coordinates()
        if coordinates is None:
            return self.awaiting_review().filter(pk=post.pk)
        overlay, channel, thread_ts = coordinates
        return self.awaiting_review().filter(overlay=overlay, slack_channel_id=channel, slack_thread_ts=thread_ts)

    def open_threads(self, posts: list["ReviewRequestPost"]) -> dict[str, tuple["ReviewRequestPost", ...]]:
        keys = {post.mr_url: post.thread_coordinates() or post.pk for post in posts}
        timestamps = {key[2] for key in keys.values() if isinstance(key, tuple)}
        unthreaded = {key for key in keys.values() if isinstance(key, int)}
        peers = self.awaiting_review().filter(models.Q(slack_thread_ts__in=timestamps) | models.Q(pk__in=unthreaded))
        groups: defaultdict[_ThreadCoordinates | int, list[ReviewRequestPost]] = defaultdict(list)
        for peer in peers:
            groups[peer.thread_coordinates() or peer.pk].append(peer)
        return {url: tuple(groups[key]) for url, key in keys.items()}

    def awaiting_review(self) -> "ReviewRequestPostQuerySet":
        return self.filter(done_at__isnull=True)

    def on_message(self, channel: str, ts: str) -> "ReviewRequestPostQuerySet":
        return self.filter(slack_channel_id=channel, slack_thread_ts=ts)

    def nagged_within(self, right_now: dt.datetime, interval: dt.timedelta) -> bool:
        return self.filter(last_nag_at__gt=right_now - interval).exists()


class ReviewRequestPost(models.Model):
    """One review-channel post tracked for nag re-pings."""

    mr_url = models.URLField(max_length=512, unique=True)
    # Null means the legacy row could not be attributed unambiguously. Per-overlay
    # scanners deliberately skip that state instead of claiming somebody else's post.
    overlay = models.CharField(  # noqa: DJ001 -- NULL is the deliberate unattributed state.
        max_length=255,
        null=True,
        blank=True,
        db_index=True,
    )
    slack_channel_id = models.CharField(max_length=64)
    slack_thread_ts = models.CharField(max_length=64)
    bot_id = models.CharField(max_length=64, blank=True)
    #: This instance posted the root identified by these Slack coordinates.
    posted_here = models.BooleanField(default=False)
    # When the review nag's re-ask last fired.
    # Null ⇒ never re-pinged; the scanner reads it to enforce no double-ping within
    # the current window. Claimed together with ``nag_count`` in one conditional UPDATE.
    last_nag_at = models.DateTimeField(null=True, blank=True)
    last_nag_reply_ts = models.CharField(max_length=64, blank=True)
    # How many times this MR has been re-asked. Drives the Fibonacci re-ask backoff:
    # each nag is due ``base_interval * fib(nag_count)`` after ``last_nag_at``, so the
    # interval widens as the count grows.
    nag_count = models.PositiveIntegerField(default=0)
    # Single-use idempotency stamp for the "now ready for review" reply posted into the
    # EXISTING Slack thread once the user lifts a pause reaction. Null ⇒ not yet resumed;
    # claimed by a conditional ``UPDATE ... WHERE resumed_at IS NULL``, which is why it
    # stays nullable with no default.
    resumed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    done_at = models.DateTimeField(null=True, blank=True)

    objects = ReviewRequestPostQuerySet.as_manager()

    class Meta:
        db_table = "teatree_review_request_post"
        ordering: ClassVar = ["-created_at"]
        indexes: ClassVar = [
            models.Index(fields=["created_at"]),
            models.Index(fields=["done_at"]),
        ]

    def __str__(self) -> str:
        return f"ReviewRequestPost[{self.mr_url}]"

    def thread_coordinates(self) -> _ThreadCoordinates | None:
        if not self.slack_channel_id or not self.slack_thread_ts:
            return None
        return self.overlay, self.slack_channel_id, self.slack_thread_ts

    def mark_posted_here(self) -> None:
        message = ReviewRequestPost.objects.on_message(self.slack_channel_id, self.slack_thread_ts)
        self.posted_here = bool(message.filter(pk=self.pk).update(posted_here=True))
