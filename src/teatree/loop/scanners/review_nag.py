"""Widening re-ask for unreviewed MRs in the review channel.

The user posts MRs to the review channel; the bot tracks each in a
``ReviewRequestPost`` row. This scanner walks the open rows each tick and, when
an MR has had **no activity for its current re-ask interval** — no thread reply,
no qualifying reaction — and is still live-open, non-draft, unapproved and unpaused, posts
one thread reply for every batch thread: the configured review-group mention
and a short re-ask on ``(channel, thread_ts)``. A missing safe mention refuses the post.
The post stays behind the on-behalf gate
(``OnBehalfSlackEgress``).

Mention. A reminder names whoever engaged (``review_channel.engaged_slack_ids``: a reaction or a reply in the
thread, or a review on the forge); with nobody engaged it mentions the review group, from the overlay's
``review_nag_text`` or ``review_group_mention``.

Cadence. The interval comes from ``review_channel.reminder_schedule``: Fibonacci days
1, 2, 3, 5, 8, 13, 21 from the previous re-ask; a slow-review repository keeps a
slower schedule (``slow_review_base_days``), then the scanner records an owner question. An expedited
ticket has a 12-hour first interval. The post itself goes through ``review_channel.send``, which refuses a
premature reminder or an unengaged recipient.

The next reminder counts from the request or the latest delivered reminder. Live thread
replies enforce the quiet window and identify colleagues who engaged.

Merged/closed safety: a MERGED MR routes through ``react_merge_on_post`` so the
``:merge:`` reaction still lands; a CLOSED MR is marked done.

Whether a nag is still owed is :func:`teatree.core.review.nag_owed.nag_decision`.
Everything but merged and closed SKIPS without closing the row, so a later
merge-react still fires: a DRAFT, an APPROVED, a colleague-REVIEWED, a PAUSED
MR and every unreadable answer, because the re-ping @-mentions colleagues.

The scanner is selected without a feature flag, but an empty or unreadable safe
mention holds its re-ask and leaves the request open.

Concurrency: one transaction claims every open sibling row in a channel/thread
before posting. A later tick sees the shared stamp and skips. A blocked or failed
post restores each row's previous stamp and count; a confirmed reply writes its
timestamp to every sibling in one update.
"""

import datetime as dt
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from functools import cache
from typing import ClassVar

from django.core.exceptions import ImproperlyConfigured
from django.utils import timezone

from teatree.core.backend_protocols import CodeHostBackend, MessagingBackend, PrOpenState
from teatree.core.colleague_actions import REVIEW_NAG_POST
from teatree.core.models import ReviewRequestPost
from teatree.core.on_behalf_egress import OnBehalfPostBlockedError, OnBehalfSlackEgress
from teatree.core.overlay_loader import get_overlay
from teatree.core.review.mr_state_question import ask_mr_state
from teatree.core.review.mr_triage import RepoOwner
from teatree.core.review.nag_owed import NagDecision, NagVerdict, hold_suppressed, nag_decision, suppression_held
from teatree.core.review.review_candidate import AUTHORSHIP_UNPROVEN, _is_self_authored
from teatree.core.review.review_channel import (
    HELD_SIGNAL,
    Kind,
    ReminderSchedule,
    ReviewChannelMessage,
    ReviewChannelRefusedError,
    engaged_slack_ids,
    mentions_for,
    quiet_until,
    reminder_schedule,
    send,
)
from teatree.core.review.review_request_text import ANOTHER_LOOK
from teatree.core.review.review_route import mr_url_is_reviewed_by_factory
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.review_nag_claim import ReviewNagClaim, ReviewNagPostReconciliationError
from teatree.loop.scanners.review_nag_mention import reask_group_mention
from teatree.loop.scanners.review_nag_pause import pause_skip
from teatree.loop.scanners.review_request_merge_react import react_merge_on_post
from teatree.on_behalf_gate import OnBehalfContext
from teatree.types import RawAPIDict

logger = logging.getLogger(__name__)

_BACKOFF_EXHAUSTED_OPTIONS = (
    "Ping the group again anyway",
    "It is waiting on me — stop asking",
    "Close it",
)
_BATCH_ATTEMPT_SIGNALS = frozenset(
    {"review_nag.ping", "review_nag.gated", "review_nag.post_failed", "review_nag.mention_held", HELD_SIGNAL}
)


@dataclass(frozen=True, slots=True)
class ReaskText:
    text: str
    held_reason: str


def _reask_text(mention: str, mr_url: str) -> ReaskText:
    if not mention:
        return ReaskText("", f"No safe reviewer mention for {mr_url}")
    return ReaskText(f"{mention} {ANOTHER_LOOK}", "")


def default_repo_owner(_slug: str) -> RepoOwner:
    """The no-ownership-model answer: every repo is on the engineering cadence.

    Deliberately NOT the ladder's fail-safe. :class:`MrFacts` defaults to the PATIENT
    owner because a triage verdict built from missing facts must not act; here the
    default is the interval this scanner has always enforced, so an overlay that
    declares no ownership keeps the cadence it shipped with. An overlay that HAS a
    model supplies its own resolver, and owns its own unknown-repo answer.
    """
    return RepoOwner.ENGINEERING


@dataclass(slots=True)
class ReviewNagScanner:
    """Walk ``ReviewRequestPost`` rows and re-ask for review on a widening schedule.

    Stateless beyond the DB rows it walks. Safe to invoke from every loop tick —
    at most one re-ping per thread per window, enforced by the ``last_nag_at`` /
    ``nag_count`` claim.

    The cadence is ``review_channel.reminder_schedule``.
    """

    messaging: MessagingBackend | None
    host: CodeHostBackend | None = None
    identities: tuple[str, ...] = field(default_factory=tuple)
    requester_slack_id: str = ""
    now: dt.datetime | None = None
    repo_owner: Callable[[str], RepoOwner] = default_repo_owner
    overlay_name: str = ""
    colleague_action: ClassVar[str] = REVIEW_NAG_POST
    name: str = "review_nag"

    def scan(self) -> list[ScanSignal]:
        messaging = self.messaging
        if messaging is None:
            return []
        right_now = self.now or timezone.now()
        signals: list[ScanSignal] = []
        attempted_threads: set[tuple[str, str]] = set()
        rows = ReviewRequestPost.objects.awaiting_review().filter(overlay=self.overlay_name)
        for post in rows.order_by("created_at"):
            thread = (post.slack_channel_id, post.slack_thread_ts)
            if thread in attempted_threads:
                continue
            signal = self._process_one(post, messaging, right_now)
            if signal is not None:
                signals.append(signal)
                if signal.kind in _BATCH_ATTEMPT_SIGNALS:
                    attempted_threads.add(thread)
        return signals

    def _process_one(
        self,
        post: ReviewRequestPost,
        messaging: MessagingBackend,
        right_now: dt.datetime,
    ) -> ScanSignal | None:
        if suppression_held(post.mr_url):
            return None
        authorship = _is_self_authored(post.mr_url, self.host, self.identities)
        if authorship is not True:
            return _authorship_skip(post, authorship=authorship)
        factory_reviewed = _factory_reviewed_skip(post, self.overlay_name)
        if factory_reviewed is not None:
            return factory_reviewed
        repo_owner = cache(self.repo_owner)
        window = self._thread_due_window(post, messaging, right_now, repo_owner=repo_owner)
        if window is None:
            return None
        schedule, visible_root = window
        host = self.host
        blocked = (
            self._mr_not_naggable(post, messaging, host, right_now, visible_root=visible_root)
            if host is not None
            else None
        )
        if host is None or blocked is not None:
            return blocked or _unreadable_state_skip(post, "no code-host backend is configured")
        return (
            _ask_owner_for_state(post, schedule.interval)
            if schedule.exhausted
            else self._post_reask(post, messaging, right_now, schedule.interval, repo_owner=repo_owner)
        )

    def _thread_due_window(
        self,
        post: ReviewRequestPost,
        messaging: MessagingBackend,
        right_now: dt.datetime,
        *,
        repo_owner: Callable[[str], RepoOwner],
    ) -> tuple[ReminderSchedule, RawAPIDict | None] | None:
        rows = list(ReviewRequestPost.objects.open_thread(post))
        if not rows:
            return None
        schedule = reminder_schedule(rows, repo_owner=repo_owner)
        if right_now < schedule.due_at:
            return None
        try:
            replies = messaging.fetch_thread_replies(channel=post.slack_channel_id, thread_ts=post.slack_thread_ts)
        except Exception as exc:  # noqa: BLE001 — a thread read must never crash a tick.
            logger.warning("review_nag: thread read failed for %s: %s", post.mr_url, exc)
            return None
        if not isinstance(replies, list):
            return None
        quiet_ends = quiet_until(replies, root=post.slack_thread_ts, owner=self.requester_slack_id, schedule=schedule)
        if quiet_ends is not None and right_now < quiet_ends:
            return None
        visible_root = next(
            (reply for reply in replies if isinstance(reply, dict) and reply.get("ts") == post.slack_thread_ts),
            None,
        )
        return schedule, visible_root

    def _mr_not_naggable(
        self,
        post: ReviewRequestPost,
        messaging: MessagingBackend,
        host: CodeHostBackend,
        right_now: dt.datetime,
        *,
        visible_root: RawAPIDict | None,
    ) -> ScanSignal | None:
        """A skip-signal unless :func:`nag_decision` says the nag is owed and the request is not paused.

        MERGED routes through :func:`react_merge_on_post` (the ``:merge:``
        reaction still lands); CLOSED marks the row done. Every other
        suppression leaves the row open so a later merge-react still fires.
        """
        decision = nag_decision(post.mr_url, host)
        settled = self._settled_skip(post, messaging, right_now, host, decision)
        if settled is not None:
            return settled
        paused = pause_skip(post, messaging, visible_root=visible_root)
        if paused is not None:
            return paused
        return _suppressed_skip(post, decision)

    def _settled_skip(
        self,
        post: ReviewRequestPost,
        messaging: MessagingBackend,
        right_now: dt.datetime,
        host: CodeHostBackend,
        decision: NagDecision,
    ) -> ScanSignal | None:
        if decision.verdict is NagVerdict.MERGED:
            return react_merge_on_post(post, messaging, host=host, identities=self.identities)
        if decision.verdict is NagVerdict.CLOSED:
            post.done_at = right_now
            post.save(update_fields=["done_at"])
            return ScanSignal(
                kind="review_nag.mr_closed",
                summary=f"Review-request post for {post.mr_url} closed — MR is closed",
                payload={"mr_url": post.mr_url, "post_id": post.pk, "open_state": PrOpenState.CLOSED.value},
            )
        if decision.verdict is NagVerdict.UNREADABLE:
            return _unreadable_state_skip(post, decision.reason)
        return None

    def _post_reask(
        self,
        post: ReviewRequestPost,
        messaging: MessagingBackend,
        right_now: dt.datetime,
        interval: dt.timedelta,
        *,
        repo_owner: Callable[[str], RepoOwner] | None = None,
    ) -> ScanSignal | None:
        reconciled = _consult_guard_before_nag(post, self.overlay_name)
        if reconciled is not None:
            return reconciled

        try:
            nag_text = get_overlay(self.overlay_name).review_nag_text
        except ImproperlyConfigured:
            nag_text = None
        text, mentionless = ("", "") if nag_text is None else nag_text(post, messaging, self.identities)
        if mentionless:
            payload = {"mr_url": post.mr_url, "post_id": post.pk}
            return ScanSignal(kind="review_nag.mentionless", summary=mentionless, payload=payload)

        claim = ReviewNagClaim.take(post, right_now, interval)
        return (
            self._send_claim(post, messaging, claim, text=text, repo_owner=repo_owner or self.repo_owner)
            if claim
            else None
        )

    def _send_claim(
        self,
        post: ReviewRequestPost,
        messaging: MessagingBackend,
        claim: ReviewNagClaim,
        *,
        text: str,
        repo_owner: Callable[[str], RepoOwner],
    ) -> ScanSignal:
        try:
            engaged, decision = self._reask(post, messaging, claim.posts, overlay_text=text)
            if decision.held_reason:
                claim.release()
                return ScanSignal(
                    kind="review_nag.mention_held",
                    summary=f"Review re-ask held for {post.mr_url}: {decision.held_reason}",
                    payload={"mr_url": post.mr_url, "error": decision.held_reason, "post_id": post.pk},
                )
            response = send(
                ReviewChannelMessage(
                    kind=Kind.REMINDER,
                    channel=post.slack_channel_id,
                    text=decision.text,
                    mr_urls=tuple(peer.mr_url for peer in claim.posts),
                    thread_ts=post.slack_thread_ts,
                    engaged=engaged,
                    schedule=reminder_schedule(claim.posts, repo_owner=repo_owner),
                    requester_slack_id=self.requester_slack_id,
                    overlay=post.overlay or "",
                ),
                messaging=messaging,
                now=claim.claimed_at,
                publish=lambda: OnBehalfSlackEgress(messaging).post(
                    channel=post.slack_channel_id,
                    text=decision.text,
                    target=post.mr_url,
                    action=REVIEW_NAG_POST,
                    thread_ts=post.slack_thread_ts,
                    destination=f"review-request thread for {post.mr_url}",
                    summary=f"re-ping #{claim.nag_count}",
                    context=OnBehalfContext(overlay=self.overlay_name or None, own_mr=True, target=post.mr_url),
                ),
            )
        except OnBehalfPostBlockedError as blocked:
            claim.release()
            return ScanSignal(
                kind=HELD_SIGNAL if isinstance(blocked, ReviewChannelRefusedError) else "review_nag.gated",
                summary=str(blocked),
                payload={"mr_url": post.mr_url, "post_id": post.pk},
            )
        except Exception as exc:  # noqa: BLE001 — not_in_channel etc.; release the claim for retry.
            claim.release()
            logger.warning("review_nag: post failed for %s on %s: %s", post.mr_url, post.slack_channel_id, exc)
            return ScanSignal(
                kind="review_nag.post_failed",
                summary=f"Slack post failed for {post.mr_url}: {exc}",
                payload={"mr_url": post.mr_url, "error": str(exc), "post_id": post.pk},
            )

        if response.get("ok") is not True:
            claim.release()
            error = str(response.get("error") or "empty response")
            outcome = ScanSignal(
                kind="review_nag.post_failed",
                summary=f"Slack post failed for {post.mr_url}: {error}",
                payload={"mr_url": post.mr_url, "error": error, "post_id": post.pk},
            )
        else:
            reply_ts = str(response.get("ts") or "")
            if not reply_ts:
                msg = f"review nag post for {post.mr_url} succeeded without a reply timestamp"
                raise ReviewNagPostReconciliationError(msg)
            claim.persist_reply_ts(reply_ts)

            post.last_nag_at = claim.claimed_at
            post.nag_count = claim.nag_count
            post.last_nag_reply_ts = reply_ts
            outcome = ScanSignal(
                kind="review_nag.ping",
                summary=f"Re-asked for review of {post.mr_url} (re-ask #{claim.nag_count})",
                payload={"mr_url": post.mr_url, "post_id": post.pk, "nag_count": claim.nag_count},
            )
        return outcome

    def _reask(
        self,
        post: ReviewRequestPost,
        messaging: MessagingBackend,
        posts: Sequence[ReviewRequestPost],
        *,
        overlay_text: str,
    ) -> tuple[frozenset[str], ReaskText]:
        """Name eligible reviewers who engaged, or fall back to the review group."""
        engaged = engaged_slack_ids(
            messaging=messaging,
            host=self.host,
            post=post,
            mr_urls=[peer.mr_url for peer in posts],
        )
        if engaged:
            return engaged, _reask_text(mentions_for(engaged, ""), post.mr_url)
        if overlay_text:
            return engaged, ReaskText(overlay_text, "")
        group = reask_group_mention(messaging, overlay_name=self.overlay_name, channel_id=post.slack_channel_id)
        return engaged, _reask_text(group, post.mr_url)


def _ask_owner_for_state(post: ReviewRequestPost, interval: dt.timedelta) -> ScanSignal | None:
    """Hand an exhausted re-ask train to the owner instead of pinging the group again.

    ``ask_mr_state`` is idempotent per merge request and bounded per tick, so a
    row that stays at the ceiling re-offers the same question rather than
    accumulating them; ``None`` (the per-tick cap refused it) leaves the row
    untouched for a later tick.
    """
    reason = (
        f"it has been re-asked {post.nag_count} times with no reply, "
        f"and the backoff has reached its {interval.days}-day ceiling."
    )
    question = ask_mr_state(mr_url=post.mr_url, reason=reason, options=_BACKOFF_EXHAUSTED_OPTIONS)
    if question is None:
        return None
    return ScanSignal(
        kind="review_nag.backoff_exhausted",
        summary=f"Asked the owner about {post.mr_url} — re-asked to the cap with no reply",
        payload={"mr_url": post.mr_url, "post_id": post.pk, "nag_count": post.nag_count},
    )


_SUPPRESSED_SKIPS = {
    NagVerdict.DRAFT: ("review_nag.mr_draft", "MR is a draft"),
    NagVerdict.APPROVED: ("review_nag.mr_approved", "MR is approved"),
    NagVerdict.REVIEWED: ("review_nag.mr_reviewed", "a colleague already reviewed it, the next move is ours"),
}


def _suppressed_skip(post: ReviewRequestPost, decision: NagDecision) -> ScanSignal | None:
    if decision.owed:
        return None
    hold_suppressed(post.mr_url)
    kind, why = _SUPPRESSED_SKIPS[decision.verdict]
    return ScanSignal(
        kind=kind,
        summary=f"Skipping nag for {post.mr_url} — {why}",
        payload={"mr_url": post.mr_url, "post_id": post.pk, "verdict": decision.verdict.value},
    )


def _factory_reviewed_skip(post: ReviewRequestPost, overlay_name: str) -> ScanSignal | None:
    """A skip-signal when the factory reviews the repo itself — the declared never-ask rows.

    First of the per-row guards so such a repo costs no thread read and takes
    no claim. ``done_at`` is deliberately left unset: the merge-react shares that
    column and still has to close the row when the merge request lands.
    """
    if not mr_url_is_reviewed_by_factory(post.mr_url, overlay_name=overlay_name):
        return None
    return ScanSignal(
        kind="review_nag.mr_factory_reviewed",
        summary=f"Skipping nag for {post.mr_url} — the factory reviews this repo itself",
        payload={"mr_url": post.mr_url, "post_id": post.pk},
    )


def _authorship_skip(post: ReviewRequestPost, *, authorship: bool | None) -> ScanSignal:
    if authorship is False:
        kind = "review_nag.foreign_author"
        reason = "the merge request was authored by a colleague"
    else:
        kind = "review_nag.authorship_unreadable"
        reason = AUTHORSHIP_UNPROVEN
    return ScanSignal(
        kind=kind,
        summary=f"Skipping nag for {post.mr_url} — {reason}",
        payload={"mr_url": post.mr_url, "post_id": post.pk, "reason": reason},
    )


def _unreadable_state_skip(post: ReviewRequestPost, why: str) -> ScanSignal:
    return ScanSignal(
        kind="review_nag.mr_state_unreadable",
        summary=f"Skipping nag for {post.mr_url} — {why}",
        payload={"mr_url": post.mr_url, "post_id": post.pk, "reason": why},
    )


def _consult_guard_before_nag(post: ReviewRequestPost, overlay_name: str) -> ScanSignal | None:
    """Live-read dedup before nagging.

    If the review was already requested again / picked up out-of-band (a user
    or another actor re-posted the MR URL in the channel window), reconcile the
    row (``done_at`` set, PR transitioned) and skip the nag so the train stops.
    Only a confirmed clean read permits the nag. Missing transport or an
    unreadable history refuses this tick without consuming the nag claim.
    """
    from teatree.core.gates.review_request_guard import ReconcileStatus, reconcile_out_of_band, resolve_guard_target

    target = resolve_guard_target(post.slack_channel_id, overlay_name=overlay_name)
    if target is None:
        return ScanSignal(
            kind="review_nag.guard_unreadable",
            summary=f"Review channel for {post.mr_url} is unreadable — holding the nag",
            payload={"mr_url": post.mr_url, "post_id": post.pk},
        )
    # The row's own review-request root carries this URL too, so counting it would
    # reconcile the row on its first due tick — retiring the nag, the `:merge:`
    # reaction and the resume reply, all three of which read `done_at`.
    result = reconcile_out_of_band(
        mr_url=post.mr_url,
        target=target,
        overlay=overlay_name,
        ignore_ts=post.slack_thread_ts,
    )
    if result.status is ReconcileStatus.ABSENT:
        return None
    if result.status is ReconcileStatus.UNREADABLE:
        return ScanSignal(
            kind="review_nag.guard_unreadable",
            summary=f"Review channel history for {post.mr_url} is unreadable — holding the nag",
            payload={"mr_url": post.mr_url, "post_id": post.pk},
        )
    return ScanSignal(
        kind="review_nag.reconciled",
        summary=f"Review for {post.mr_url} already requested out-of-band — nag train stopped",
        payload={"mr_url": post.mr_url, "permalink": result.permalink, "post_id": post.pk},
    )
