"""Send the review request the triage ladder finds owed.

:class:`~teatree.loop.scanners.mr_triage_scan.MrTriageScanner` decides; this acts on its
``REQUEST_REVIEW`` verdicts through the sanctioned ``review_request_post`` command, so the
dedup claim, the posture gate, the send-proxy, the post and the ``ReviewRequestPost`` record
stay in that one chokepoint, with the factory's own review of the live head, its hold notes, its
own text and the recheck of that head right before the post, which the command does for every
sender. What this caller adds is the owner's answer at the listed head and the owning ticket.

A refusal asks the owner once per head, and an answer at a head is final for that head. The
refusals in :data:`~teatree.core.review.review_request_waits.QUIET_WAITS` retry on their own and
ask no one; every other one, including a reason added later, is put to the owner. A pass stops
after ``max_posts_per_tick`` landed posts, and one merge request raising never ends the pass for
the rest.
"""

import io
import logging
from contextlib import suppress
from dataclasses import dataclass, field
from typing import ClassVar, Protocol

from teatree.core.colleague_actions import REVIEW_REQUEST_POST
from teatree.core.merge.ticket_resolution import resolve_gated_ticket
from teatree.core.models.ticket_start_record import StartHold
from teatree.core.review.mr_state_question import (
    ask_owner_to_post,
    declines_the_post,
    owner_answer_at_head,
    retire_head_bound_question,
    retire_mr_state_question,
)
from teatree.core.review.mr_triage import TriageAction, TriageReason
from teatree.core.review.own_review_hold import HEAD_UNREADABLE, OWN_TEXT_UNREPAIRED
from teatree.loop.scanners.base import ScanSignal, SignalPayload
from teatree.loop.scanners.mr_triage_scan import MrTriageScanner, TriagedMr
from teatree.loop.scanners.my_prs import _str_field
from teatree.loop.scanners.pr_payload import head_sha
from teatree.loop.scanners.review_ask_gate import text_repair_signal
from teatree.types import RawAPIDict
from teatree.utils.machine_json import last_json_object
from teatree.utils.pr_ref import PrRef
from teatree.utils.url_slug import pr_ref_from_url

logger = logging.getLogger(__name__)

_SENT = "review_request.sent"


class ReviewRequestPoster(Protocol):
    def post(self, *, mr_url: str, ticket_id: str, head_sha: str) -> RawAPIDict: ...


@dataclass(frozen=True, slots=True)
class CallCommandReviewRequestPoster:
    """The ``review_request_post`` command; its printed JSON verdict is the result."""

    approver: str = "review_request_send"

    def post(self, *, mr_url: str, ticket_id: str, head_sha: str) -> RawAPIDict:
        from teatree.core.machine_output import call_command_streamed

        out = io.StringIO()
        with suppress(SystemExit):
            call_command_streamed(
                "review_request_post",
                *("--mr-url", mr_url, "--approver", self.approver),
                *("--ticket-id", ticket_id, "--head-sha", head_sha),
                stream=out,
            )
        verdict = last_json_object(out.getvalue())
        if verdict is None:
            logger.warning(
                "review_request_send: no verdict from review_request_post for %s: %s", mr_url, out.getvalue()
            )
            return {"action": "refused", "reason": "unreadable_result"}
        return verdict


@dataclass(slots=True)
class ReviewRequestSendScanner:
    """Send each owed review request, stopping once ``max_posts_per_tick`` have landed this pass."""

    triage: MrTriageScanner
    poster: ReviewRequestPoster = field(default_factory=CallCommandReviewRequestPoster)
    max_posts_per_tick: int = 3
    colleague_action: ClassVar[str] = REVIEW_REQUEST_POST
    name: str = "review_request_send"

    def scan(self) -> list[ScanSignal]:
        signals: list[ScanSignal] = []
        posts = 0
        for item in self.triage.triaged():
            if item.verdict.action is not TriageAction.REQUEST_REVIEW:
                if item.verdict.reason is TriageReason.CI_NOT_GREEN and not head_sha(item.pr):
                    signals.append(_deferred(item, HEAD_UNREADABLE))
                continue
            if posts == self.max_posts_per_tick:
                break
            try:
                signal = self._act(item)
            except Exception as exc:
                logger.exception("review_request_send: sending the review request for %s raised", item.url)
                signal = _deferred(item, f"error:{type(exc).__name__}")
            if signal.kind == _SENT:
                posts += 1
            signals.append(signal)
        return signals

    def _act(self, item: TriagedMr) -> ScanSignal:
        if StartHold.covers(item.url):
            return _deferred(item, "start_hold")
        ref = pr_ref_from_url(item.url)
        sha = head_sha(item.pr)
        if ref is None or not sha:
            return _deferred(item, HEAD_UNREADABLE)
        if declines_the_post(owner_answer_at_head(item.url, head_sha=sha)):
            return _deferred(item, "owner_declined")
        return self._send(item, ref, sha)

    def _send(self, item: TriagedMr, ref: PrRef, sha: str) -> ScanSignal:
        ticket = resolve_gated_ticket(slug=ref.slug, pr_id=ref.pr_id)
        result = self.poster.post(mr_url=item.url, ticket_id=str(ticket.pk) if ticket else "", head_sha=sha)
        return _outcome(item, sha, result, overlay=self.triage.overlay_name)


def _outcome(item: TriagedMr, sha: str, result: RawAPIDict, *, overlay: str) -> ScanSignal:
    from teatree.core.review.review_request_waits import OWN_WORK_WAITS, QUIET_WAITS

    action = str(result.get("action") or "")
    reason = str(result.get("reason") or "")
    if action == "post":
        retire_mr_state_question(item.url, reason="the review request was sent")
        return _sent(item, str(result.get("permalink") or ""))
    if reason == OWN_TEXT_UNREPAIRED:
        detail = str(result.get("detail") or "")
        return text_repair_signal(item.url, head=sha, overlay=overlay, detail=detail, listing=item.pr)
    if reason in OWN_WORK_WAITS:
        retire_head_bound_question(item.url, reason="the factory's own work on this head comes first")
        return _deferred(item, reason, detail=str(result.get("detail") or ""))
    if reason in QUIET_WAITS:
        return _deferred(item, f"{action}:{reason}")
    return _ask(item, sha, reason or action or "no_verdict")


def _ask(item: TriagedMr, sha: str, reason: str) -> ScanSignal:
    """Refuse *item* and put it to the owner; a head they already answered about is not asked again."""
    question = ask_owner_to_post(mr_url=item.url, title=_str_field(item.pr, "title"), head_sha=sha, reason=reason)
    asked = question is not None
    return ScanSignal(
        kind="review_request.send_refused",
        summary=_summary(item, "refused", f"{reason}; owner {'asked' if asked else 'not asked'}"),
        payload={**_payload(item, reason=reason), "asked": asked},
    )


def _sent(item: TriagedMr, permalink: str) -> ScanSignal:
    return ScanSignal(
        kind=_SENT, summary=_summary(item, "sent", permalink), payload=_payload(item, permalink=permalink)
    )


def _deferred(item: TriagedMr, reason: str, *, detail: str = "") -> ScanSignal:
    head = head_sha(item.pr)
    return ScanSignal(
        kind="review_request.send_deferred",
        summary=_summary(item, "deferred", f"{reason}: {detail}" if detail else reason),
        payload={**_payload(item, reason=reason), "detail": detail, **({"head_sha": head} if head else {})},
    )


def _summary(item: TriagedMr, verdict: str, detail: str) -> str:
    return f"{item.url} review request {verdict} ({detail}): {_str_field(item.pr, 'title')}"


def _payload(item: TriagedMr, *, reason: str = "", permalink: str = "") -> SignalPayload:
    return {"url": item.url, "title": _str_field(item.pr, "title"), "reason": reason, "permalink": permalink}


__all__ = ["CallCommandReviewRequestPoster", "ReviewRequestPoster", "ReviewRequestSendScanner"]
