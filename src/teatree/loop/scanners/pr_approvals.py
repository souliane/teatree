"""Poll ``REVIEW_REQUESTED`` and ``APPROVED`` PRs for the forge's approval.

Every tick it reads each such row's live forge approval (the GitLab approvals
endpoint) via :func:`sync_forge_approvals` and moves an approved one to ``APPROVED``, and an ``APPROVED``
one whose approval is gone back to ``REVIEW_REQUESTED``. An ``OPEN`` row whose review request the factory
already posted (a ``ReviewRequestPost`` with a thread) is moved to ``REVIEW_REQUESTED`` first, from that
record alone, and keeps the message's link. A row whose approval changed has every review-request message
naming it re-read, the same re-read a merge-request event runs: the green check comes only from the forge's
approvals of every MR on the message (``OutcomeReactor``). The forge approval read is a plain GET, never a write.

The scanner resolves its code host from its overlay (:func:`code_host_from_overlay`)
so it can be registered through the shared single-overlay messaging builder
(:func:`~teatree.loop.domain_jobs._inbound_messaging_jobs`) without a per-host
fan-out; an explicit ``host`` may be injected for tests.
"""

import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, ClassVar

from django.db import transaction

from teatree.core.backend_protocols import approval_granted, approval_withdrawn
from teatree.core.colleague_actions import MERGE_REACTION
from teatree.loop.scanners.base import ScanSignal
from teatree.utils.slack_links import slack_permalink
from teatree.utils.url_slug import pr_ref_from_url

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from teatree.core.backend_protocols import CodeHostBackend
    from teatree.core.models import PullRequest

logger = logging.getLogger(__name__)

type ApprovalCheckRecheck = Callable[[str, int], None]


def sync_forge_approvals(
    host: "CodeHostBackend", prs: "Iterable[PullRequest]", *, recheck_checks: "ApprovalCheckRecheck | None" = None
) -> "list[PullRequest]":
    """Follow the forge's approval on each ``REVIEW_REQUESTED`` or ``APPROVED`` row.

    A row the forge approves (``approval_granted``) moves to ``APPROVED``; an ``APPROVED`` row whose approval
    is gone (a push reset it, an approver withdrew) moves back to ``REVIEW_REQUESTED``. Per-row isolation: an
    auth failure, a deleted PR, or a refused transition is logged and skipped. Returns the rows newly approved.
    """
    from teatree.core.models import PullRequest

    approved: list[PullRequest] = []
    changed: list[PullRequest] = []
    for row in prs:
        if row.state not in {PullRequest.State.REVIEW_REQUESTED, PullRequest.State.APPROVED}:
            continue
        try:
            pr_iid = int(row.iid)
        except (TypeError, ValueError):
            continue
        try:
            state = host.get_mr_approvals(repo=row.repo, pr_iid=pr_iid)
            was_approved = row.state == PullRequest.State.APPROVED
            if was_approved == approval_granted(state) or (was_approved and not approval_withdrawn(state)):
                continue
            with transaction.atomic():
                if was_approved:
                    row.lose_approval()
                else:
                    row.approve()
                row.save()
        except Exception:
            logger.exception("forge-approval sync failed for %s — skipping", row.url)
            continue
        changed.append(row)
        if not was_approved:
            approved.append(row)
    if recheck_checks is not None:
        _recheck_checks_of(changed, recheck_checks)
    return approved


def _recheck_checks_of(rows: "Iterable[PullRequest]", recheck_checks: ApprovalCheckRecheck) -> None:
    for row in rows:
        try:
            if (ref := pr_ref_from_url(row.url)) is not None:
                recheck_checks(ref.slug, ref.pr_id)
        except Exception:
            logger.exception("approval check re-read failed for %s", row.url)


def adopt_recorded_review_requests(prs: "Iterable[PullRequest]") -> None:
    """Take each row's recorded review request: OPEN moves to ``REVIEW_REQUESTED``, and the row links the message."""
    from teatree.core.gates.review_request_guard import canonical_mr_url
    from teatree.core.models import PullRequest, ReviewRequestPost

    rows = [row for row in prs if row.state in {PullRequest.State.OPEN, PullRequest.State.REVIEW_REQUESTED}]
    if not rows:
        return
    posted = {
        post.mr_url: post
        for post in ReviewRequestPost.objects.filter(mr_url__in={canonical_mr_url(row.url) for row in rows}).exclude(
            slack_thread_ts=""
        )
    }
    for row in rows:
        if (post := posted.get(canonical_mr_url(row.url))) is None:
            continue
        message_link = slack_permalink(post.slack_channel_id, post.slack_thread_ts)
        if row.state == PullRequest.State.OPEN:
            try:
                row.record_review_request(slack_url=message_link, review_requested_at=post.created_at)
            except Exception:
                logger.exception("review-request adoption failed for %s — skipping", row.url)
        elif message_link and not row.slack_url:
            row.slack_url = message_link
            row.save(update_fields=["slack_url"])


@dataclass(slots=True)
class PrApprovalScanner:
    """Emit ``pr.approved`` and drive forge-approved review-requested PRs to ``APPROVED``.

    ``overlay`` scopes which PR rows are polled (an empty overlay is the
    single-overlay default); ``host`` is resolved from the overlay at scan time
    unless injected.
    """

    overlay: str = ""
    host: "CodeHostBackend | None" = field(default=None)
    recheck_checks: "ApprovalCheckRecheck | None" = None
    colleague_action: ClassVar[str] = MERGE_REACTION
    name: str = "pr_approvals"

    def scan(self) -> list[ScanSignal]:
        from teatree.core.models import PullRequest

        rows = list(PullRequest.objects.approval_followed().select_related("ticket"))
        return self.settle([row for row in rows if row.overlay == self.overlay] if self.overlay else rows)

    def settle(self, rows: "Iterable[PullRequest]") -> list[ScanSignal]:
        """The one decision on these rows' approval, for a poll tick and for an approval event alike."""
        from teatree.core.models import PullRequest

        host = self.host or self._resolve_host()
        if host is None:
            return []
        followed = list(rows)
        adopt_recorded_review_requests(followed)
        reviewed = [row for row in followed if row.state != PullRequest.State.OPEN]
        if not reviewed:
            return []
        return [
            ScanSignal(
                kind="pr.approved",
                summary=f"forge-approved: {row.repo}#{row.iid}",
                payload={"url": row.url, "repo": row.repo, "iid": row.iid, "overlay": row.overlay},
            )
            for row in sync_forge_approvals(host, reviewed, recheck_checks=self.recheck_checks)
        ]

    def _resolve_host(self) -> "CodeHostBackend | None":
        from teatree.core.backend_factory import code_host_from_overlay

        try:
            return code_host_from_overlay(self.overlay or None)
        except Exception:
            logger.exception("PrApprovalScanner: could not resolve a code host for overlay %r", self.overlay)
            return None
