"""Recorder for bot review-request posts.

When the bot posts an MR to the review channel,
it must call :func:`record_review_request_post` so the nag scanner can
detect "already posted" MRs and escalate the cadence.

This module is the *write* surface. The *read* path lives in
:mod:`teatree.loop.scanners.review_nag`.

The seeder is idempotent on ``mr_url``: a retried post for the same MR
URL updates the existing row's thread reference rather than failing on
the unique-key collision. This handles the case where the bot's initial
post succeeded but the audit row write was lost to a transient failure.
"""

import logging

from django.db import transaction

from teatree.core.models import ReviewRequestPost, ScannedBroadcast
from teatree.utils.url_slug import pr_ref_from_url

logger = logging.getLogger(__name__)


def record_review_request_post(
    *,
    mr_url: str,
    slack_channel_id: str,
    slack_thread_ts: str,
    overlay: str,
    bot_id: str = "",
) -> ReviewRequestPost:
    """Persist (or update) a ``ReviewRequestPost`` for *mr_url*.

    Idempotent on ``mr_url``: a re-post overwrites the channel and
    thread reference but leaves ``last_nag_at``, ``nag_count`` and
    ``done_at`` alone so the nag state — including how far the backoff
    has already widened — is preserved across retries. A different root clears
    the previous root's publisher evidence.
    """
    with transaction.atomic():
        post, created = ReviewRequestPost.objects.select_for_update().get_or_create(
            mr_url=mr_url,
            defaults={
                "slack_channel_id": slack_channel_id,
                "slack_thread_ts": slack_thread_ts,
                "bot_id": bot_id,
                "overlay": overlay,
            },
        )
        if not created:
            update_fields = ["slack_channel_id", "slack_thread_ts", "bot_id"]
            if (post.slack_channel_id, post.slack_thread_ts) != (slack_channel_id, slack_thread_ts):
                post.posted_here = False
                update_fields.append("posted_here")
            post.slack_channel_id = slack_channel_id
            post.slack_thread_ts = slack_thread_ts
            if bot_id:
                post.bot_id = bot_id
            if post.overlay is None:
                post.overlay = overlay
                update_fields.append("overlay")
            post.save(update_fields=update_fields)
    logger.info(
        "review_request_post recorded (created=%s): mr_url=%s channel=%s thread=%s",
        created,
        mr_url,
        slack_channel_id,
        slack_thread_ts,
    )
    return post


def review_request_messages(slug: str, pr_id: int) -> list[tuple[str, str, str]]:
    """Every ``(channel, ts, mr_url)`` of a review-request message naming the PR, own requests first, newest next."""

    def names_the_pr(url: str) -> bool:
        ref = pr_ref_from_url(url)
        return ref is not None and ref.slug == slug and ref.pr_id == pr_id

    found: dict[tuple[str, str], str] = {}
    for post in ReviewRequestPost.objects.exclude(slack_thread_ts="").exclude(slack_channel_id=""):
        if names_the_pr(post.mr_url):
            found.setdefault((post.slack_channel_id, post.slack_thread_ts), post.mr_url)
    for broadcast in ScannedBroadcast.objects.order_by("-observed_at"):
        for url in broadcast.mr_urls:
            if names_the_pr(url):
                found.setdefault((broadcast.channel, broadcast.slack_ts), url)
    return [(channel, ts, url) for (channel, ts), url in found.items()]


__all__ = ["record_review_request_post", "review_request_messages"]
