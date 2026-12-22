"""R3 — a paused review request resumes IN ITS OWN THREAD, never as a second broadcast.

The owner holds a review request by reacting to its Slack message with a pause
emoji: "more to fix, not reviewable yet". When the merge request later becomes
genuinely ready, a fresh top-level post would split the discussion in two — the
reviewers who already saw the request now hold two messages for one merge
request, and the thread carrying the context is the one nobody is reading. So
the resume is a short reply INTO the existing thread, on the ``(channel,
thread_ts)`` coordinates the ``ReviewRequestPost`` row already holds.

``resumed_at`` is the single-use stamp, claimed with a conditional ``UPDATE ...
WHERE resumed_at IS NULL`` *before* the post: two concurrent ticks read the same
open row, so a claim taken afterwards would let both reply. The tick that loses
the claim matches zero rows and stands down. A gated or failed post RELEASES the
claim, because a one-shot consumed by a missing approval or a Slack outage is a
resume that never happens.

An UNREADABLE pause is surfaced rather than skipped in silence. To every caller
downstream a failed read looks exactly like a request nobody held, so a scanner
that treats it as "not paused" reports a healthy queue while the resume it owes
is structurally unreachable — the same laundering
:mod:`teatree.core.review.review_pause` refuses to do at the reader.

Readiness is the forge's own answer and fails CLOSED: only a code-host-CONFIRMED
open, non-draft, unapproved merge request (:func:`review_ask_decision`) whose
branch-protection-required checks are live-green resumes. An unparsable URL, an unreadable draft flag and a
rollup that errors each hold the request, because the reply tells colleagues the
merge request is reviewable and an unverified one is exactly the claim this rule
exists to keep off the channel.

Unconditional. The repo-exemption guard, the fail-closed readiness ladder and
``review_channel.send`` keep an unsafe reply off a colleague thread, never a flag.
The reply names whoever engaged (a reaction, a reply or a forge review), else the review group.
"""

import datetime as dt
import logging
from dataclasses import dataclass, field
from typing import ClassVar

from django.utils import timezone

from teatree.core.backend_protocols import CodeHostBackend, DraftState, MessagingBackend
from teatree.core.colleague_actions import REVIEW_REQUEST_RESUME_POST
from teatree.core.gates.review_request_draft_gate import draft_state
from teatree.core.merge.ci_rollup import CodeHostQuery
from teatree.core.models import ReviewRequestPost
from teatree.core.models.ticket_start_record import StartHold
from teatree.core.on_behalf_egress import OnBehalfPostBlockedError, OnBehalfSlackEgress
from teatree.core.review.nag_owed import review_ask_decision
from teatree.core.review.review_candidate import AUTHORSHIP_UNPROVEN, _is_self_authored
from teatree.core.review.review_channel import (
    HELD_SIGNAL,
    Kind,
    ReviewChannelMessage,
    ReviewChannelRefusedError,
    engaged_slack_ids,
    mentions_for,
    send,
)
from teatree.core.review.review_pause import PauseState, read_pause_state
from teatree.core.review.review_request_text import render_review_request, request_prefix
from teatree.core.review.review_route import mr_url_is_reviewed_by_factory
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.review_ask_gate import AskAgain, ask_review_again
from teatree.loop.scanners.review_nag_mention import reask_group_mention
from teatree.on_behalf_gate import OnBehalfContext
from teatree.utils.url_slug import pr_ref_from_url

logger = logging.getLogger(__name__)

#: The reply the owner would have typed themselves — one line, no signature, no
#: footer, nothing that reads as machine-generated on a colleague's thread.
RESUME_REPLY_TEXT = "Now ready for review."

RESUME_POST_ACTION = REVIEW_REQUEST_RESUME_POST

_CHECKS_GREEN = "green"


def _claim_resume(post: ReviewRequestPost, claimed_at: dt.datetime) -> bool:
    """Take the one-shot, refusing a row RETIRED since the queryset read it.

    ``done_at`` is re-checked in the same conditional UPDATE: a merge-react landing
    between the listing and the claim would otherwise still get "Now ready for
    review." posted onto an already-merged merge request.
    """
    return (
        ReviewRequestPost.objects.filter(pk=post.pk, resumed_at__isnull=True, done_at__isnull=True).update(
            resumed_at=claimed_at
        )
        == 1
    )


def _release_resume(post: ReviewRequestPost, claimed_at: dt.datetime) -> None:
    ReviewRequestPost.objects.filter(pk=post.pk, resumed_at=claimed_at).update(resumed_at=None)


def _required_checks_green(mr_url: str, host: CodeHostBackend) -> bool:
    """Resume ONLY on a proven-green rollup — a whitelist, deliberately not a red denylist.

    Every other verdict holds: ``failed``, ``pending``, and ``unreadable`` (the
    rollup could not be read, so nothing was proven about it). Keeping this an
    equality test against GREEN is what makes a newly-introduced verdict fail
    closed here by construction instead of by someone remembering to add it.
    """
    ref = pr_ref_from_url(mr_url)
    if ref is None:
        logger.warning("review_request_resume: unparsable merge request URL %s — holding the resume", mr_url)
        return False
    try:
        return CodeHostQuery(ref=ref, backend=host).required_checks_status() == _CHECKS_GREEN
    except Exception:
        logger.exception("review_request_resume: required-checks read failed for %s — holding the resume", mr_url)
        return False


def _claim_and_reply(
    post: ReviewRequestPost,
    messaging: MessagingBackend,
    *,
    mention: str,
    engaged: frozenset[str],
    context: OnBehalfContext,
) -> ScanSignal | None:
    """Claim the one-shot, reply in the tracked thread, release the claim on any refusal.

    One ``claimed_at`` governs both the claim and its release, so the conditional
    release can never miss the row it wrote. ``None`` means another tick holds the
    claim and this one stands down without posting.
    """
    claimed_at = timezone.now()
    if not _claim_resume(post, claimed_at):
        return None
    if not (mention or request_prefix(post.overlay or "")):
        _release_resume(post, claimed_at)
        return ScanSignal(
            kind="review_request.resume_mention_held",
            summary=f"Resume held for {post.mr_url}: no safe reviewer mention",
            payload={"mr_url": post.mr_url, "post_id": post.pk},
        )
    try:
        text = render_review_request(mention, RESUME_REPLY_TEXT, overlay=post.overlay or "")
        response = send(
            ReviewChannelMessage(
                kind=Kind.FOLLOW_UP,
                channel=post.slack_channel_id,
                text=text,
                mr_urls=(post.mr_url,),
                thread_ts=post.slack_thread_ts,
                engaged=engaged,
                overlay=post.overlay or "",
            ),
            messaging=messaging,
            publish=lambda: OnBehalfSlackEgress(messaging).post(
                channel=post.slack_channel_id,
                text=text,
                target=post.mr_url,
                action=RESUME_POST_ACTION,
                thread_ts=post.slack_thread_ts,
                destination=f"review-request thread for {post.mr_url}",
                summary="now ready for review",
                context=context,
            ),
        )
    except OnBehalfPostBlockedError as blocked:
        _release_resume(post, claimed_at)
        return ScanSignal(
            kind=HELD_SIGNAL if isinstance(blocked, ReviewChannelRefusedError) else "review_request.resume_gated",
            summary=str(blocked),
            payload={"mr_url": post.mr_url, "post_id": post.pk},
        )
    except Exception as exc:
        _release_resume(post, claimed_at)
        logger.exception("review_request_resume: reply failed for %s on %s", post.mr_url, post.slack_channel_id)
        return _resume_failed(post, error=str(exc))
    if response.get("ok") is not True:
        _release_resume(post, claimed_at)
        return _resume_failed(post, error=str(response.get("error") or "empty response"))
    return ScanSignal(
        kind="review_request.resumed",
        summary=f"Replied in thread — {post.mr_url} is ready for review again",
        payload={"mr_url": post.mr_url, "post_id": post.pk},
    )


@dataclass(slots=True)
class ReviewRequestResumeScanner:
    """Reply "now ready for review" in a paused request's own thread once its MR goes green.

    Stateless beyond the ``ReviewRequestPost`` rows it walks: ``resumed_at``
    carries the whole idempotency contract, so the scanner is safe on every tick.
    """

    messaging: MessagingBackend | None
    host: CodeHostBackend | None = None
    identities: tuple[str, ...] = field(default_factory=tuple)
    requester_slack_id: str = ""
    overlay: str = ""
    colleague_action: ClassVar[str] = REVIEW_REQUEST_RESUME_POST
    name: str = "review_request_resume"

    def scan(self) -> list[ScanSignal]:
        messaging = self.messaging
        host = self.host
        if messaging is None:
            return []
        open_rows = ReviewRequestPost.objects.filter(
            done_at__isnull=True,
            resumed_at__isnull=True,
            overlay=self.overlay,
        )
        signals = (self._process_one(post, messaging, host) for post in open_rows.order_by("created_at"))
        return [signal for signal in signals if signal is not None]

    def _process_one(
        self,
        post: ReviewRequestPost,
        messaging: MessagingBackend,
        host: CodeHostBackend | None,
    ) -> ScanSignal | None:
        authorship = _is_self_authored(post.mr_url, host, self.identities)
        if authorship is not True or host is None:
            return _authorship_skip(post, authorship=authorship if host is not None else None)
        # The reply asks colleagues to review, so a factory-reviewed repo is skipped here too.
        if mr_url_is_reviewed_by_factory(post.mr_url, overlay_name=self.overlay) or StartHold.covers(post.mr_url):
            return None
        pause = read_pause_state(post, messaging)
        if pause is PauseState.UNKNOWN:
            return ScanSignal(
                kind="review_request.pause_unreadable",
                summary=f"Pause state for {post.mr_url} is unreadable — holding its resume reply",
                payload={"mr_url": post.mr_url, "post_id": post.pk},
            )
        if pause is not PauseState.PAUSED or (asked := self._ready(post.mr_url, host)) is None:
            return None
        return self._reply_at_head(post, messaging, host, asked)

    def _reply_at_head(
        self, post: ReviewRequestPost, messaging: MessagingBackend, host: CodeHostBackend, asked: AskAgain
    ) -> ScanSignal | None:
        try:
            engaged = engaged_slack_ids(
                messaging=messaging,
                host=host,
                post=post,
            )
            group = reask_group_mention(messaging, overlay_name=self.overlay, channel_id=post.slack_channel_id)
            mention = mentions_for(engaged, group)
        except Exception as exc:
            logger.exception("review_request_resume: mention lookup failed for %s", post.mr_url)
            return _resume_failed(post, error=str(exc))
        # The head is read again right before the reply: a push since the gate judged it waits for its own review.
        if moved := asked.still_at_head(post.mr_url, overlay_name=self.overlay):
            return ScanSignal(
                kind="review_request.resume_gated", summary=moved, payload={"mr_url": post.mr_url, "post_id": post.pk}
            )
        return _claim_and_reply(
            post,
            messaging,
            mention=mention,
            engaged=engaged,
            context=OnBehalfContext(overlay=self.overlay or None, own_mr=True, target=post.mr_url),
        )

    def _ready(self, mr_url: str, host: CodeHostBackend) -> AskAgain | None:
        """The head the resume is asked at, when the merge request is ready to be asked again there; else ``None``."""
        if draft_state(mr_url, overlay_name=self.overlay) is not DraftState.NOT_DRAFT:
            return None
        if not (review_ask_decision(mr_url, host).owed and _required_checks_green(mr_url, host)):
            return None
        asked = ask_review_again(mr_url, overlay_name=self.overlay)
        return asked if asked.refusal is None else None


def _resume_failed(post: ReviewRequestPost, *, error: str) -> ScanSignal:
    return ScanSignal(
        kind="review_request.resume_failed",
        summary=f"Slack resume reply failed for {post.mr_url}: {error}",
        payload={"mr_url": post.mr_url, "error": error, "post_id": post.pk},
    )


def _authorship_skip(post: ReviewRequestPost, *, authorship: bool | None) -> ScanSignal:
    if authorship is False:
        kind = "review_request.foreign_author"
        reason = "the merge request was authored by a colleague"
    else:
        kind = "review_request.authorship_unreadable"
        reason = AUTHORSHIP_UNPROVEN
    return ScanSignal(
        kind=kind,
        summary=f"Holding resume for {post.mr_url} — {reason}",
        payload={"mr_url": post.mr_url, "post_id": post.pk, "reason": reason},
    )
