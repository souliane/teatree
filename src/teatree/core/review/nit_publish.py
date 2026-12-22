"""Publish NITs and stamp the exact points whose forge writes read back."""

import hashlib
import logging
from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from teatree.core.backend_registry import get_backend_provider
from teatree.core.modelkit.task_failure_taxonomy import is_comment_check_refusal
from teatree.core.models.finding_standard import FindingKind
from teatree.core.models.merge_clear import MergeClear
from teatree.core.models.pull_request import PullRequest
from teatree.core.models.review_verdict import ReviewVerdict
from teatree.core.models.ticket import Ticket
from teatree.core.on_behalf_gate_recorded import OnBehalfPostBlockedError
from teatree.core.overlay_loader import get_overlay_for_ticket
from teatree.core.review.nit_follow_up import NitForgeUnreadableError
from teatree.core.review.nit_lane import NitLaneError, NitPoint, nit_point_marker, review_nits, track_nits
from teatree.core.review.verdict_findings_notice import tell_owner_once_per_refusal_kind
from teatree.utils.url_slug import pr_ref_from_url

if TYPE_CHECKING:
    from teatree.core.models.critic_verdict import CriticItemVerdict
    from teatree.core.models.finding_standard import Finding
    from teatree.core.models.pull_request import PullRequestQuerySet
    from teatree.core.models.types import JSONObject


_RECEIPTS_KEY = "nit_lane_receipts"
_PUBLICATION_KEY = "nit_publication"


def critic_nits(items: Iterable["CriticItemVerdict"]) -> tuple[NitPoint, ...]:
    return tuple(
        dict.fromkeys(
            NitPoint(point.file, point.line, point.summary)
            for item in items
            for point in item.points
            if point.kind == FindingKind.NIT
        )
    )


def _recognised_urls(rows: "PullRequestQuerySet") -> set[str]:
    return {url for url in rows.values_list("url", flat=True) if pr_ref_from_url(url)}


def pr_url_for_nits(ticket: "Ticket", head_sha: str) -> str:
    rows = PullRequest.objects.filter(ticket=ticket)
    urls = _recognised_urls(rows)
    if len(urls) == 1:
        return urls.pop()
    if len(live := _recognised_urls(rows.live())) == 1:
        return live.pop()
    if not urls and pr_ref_from_url(ticket.issue_url):
        return ticket.issue_url
    clears = MergeClear.objects.filter(ticket=ticket, reviewed_sha=head_sha).order_by("-pk")
    refs = {(row.slug.casefold(), row.pr_id, row.host_kind) for row in clears}
    if len(refs) != 1:
        return ""
    slug, pr_id, host_kind = refs.pop()
    recorded = PullRequest.objects.recorded_pr_url(slug=slug, pr_id=pr_id, host_kind=host_kind)
    if recorded:
        return recorded
    from teatree.core.checking import build_pr_url

    return build_pr_url(slug=slug, pr_id=pr_id, code_host=host_kind)


def nit_retry_named(ticket: "Ticket") -> str:
    """Which retry publishes a pending or failed nit publication again: the review-done scan, else the merge gate."""
    if ticket.role == Ticket.Role.REVIEWER:
        return "the review-done scan retries it while the review is recent"
    return "the merge gate retries it"


def publish_review_nits_with_recovery(
    ticket: "Ticket", head_sha: str, findings: "list[Finding]", *, pr_url: str | None = None
) -> str:
    """Publish the NITs among *findings*, keeping a pending/failed/published marker; returns the refusal or ``""``."""
    if not (points := review_nits(findings)):
        return ""
    try:
        publish_nits_with_marker(ticket, head_sha, points, pr_url=pr_url)
    except NitLaneError as exc:
        if getattr(exc, "head_unreadable", False):
            logging.getLogger(__name__).warning(
                "NIT publication for ticket %s at %s deferred; %s: %s",
                ticket.pk,
                head_sha,
                nit_retry_named(ticket),
                exc,
            )
            return ""
        return f"review NIT publication refused: {exc}"
    except OnBehalfPostBlockedError as exc:
        logging.getLogger(__name__).warning(
            "NIT publication for ticket %s at %s withheld by the posting gate; %s: %s",
            ticket.pk,
            head_sha,
            nit_retry_named(ticket),
            exc,
        )
    return ""


@dataclass(frozen=True, slots=True)
class _PublicationMarker:
    status: str = ""
    error: str = ""
    wording: str = ""

    @classmethod
    def at(cls, ticket: "Ticket", head_sha: str) -> "_PublicationMarker":
        extra = ticket.extra if isinstance(ticket.extra, dict) else {}
        publication = extra.get(_PUBLICATION_KEY)
        marker = publication.get(head_sha) if isinstance(publication, dict) else None
        if not isinstance(marker, dict):
            return cls()
        return cls(*(str(marker.get(field, "")) for field in ("status", "error", "wording")))


def nit_publication_status(ticket: "Ticket", head_sha: str) -> str:
    return _PublicationMarker.at(ticket, head_sha).status


def _wording_of(points: tuple[NitPoint, ...]) -> str:
    said = "\x1e".join(sorted("\x1f".join((point.file, str(point.line), point.summary)) for point in points))
    return hashlib.sha256(said.encode()).hexdigest()[:16]


def nit_wording_refused(ticket: "Ticket", head_sha: str, points: tuple[NitPoint, ...]) -> bool:
    """Whether the publication at *head_sha* failed on its wording and *points* still say the same."""
    marker = _PublicationMarker.at(ticket, head_sha)
    return (
        marker.status == "failed" and is_comment_check_refusal(marker.error) and marker.wording == _wording_of(points)
    )


def publish_nits_with_marker(
    ticket: "Ticket", head_sha: str, points: tuple[NitPoint, ...], *, pr_url: str | None = None
) -> None:
    ticket.merge_extra(merge_into_dicts={_PUBLICATION_KEY: {head_sha: {"status": "pending"}}})
    try:
        publish_nits(ticket, pr_url if pr_url is not None else _attributable_pr_url(ticket, head_sha), head_sha, points)
    except OnBehalfPostBlockedError:
        raise
    except Exception as exc:
        failed = {"status": "failed", "error": str(exc), "wording": _wording_of(points)}
        ticket.merge_extra(merge_into_dicts={_PUBLICATION_KEY: {head_sha: failed}})
        if isinstance(exc, NitForgeUnreadableError):
            _tell_owner_the_nits_wait(ticket, head_sha, exc)
        raise
    ticket.merge_extra(merge_into_dicts={_PUBLICATION_KEY: {head_sha: {"status": "published"}}})


def _tell_owner_the_nits_wait(ticket: "Ticket", head_sha: str, unread: NitForgeUnreadableError) -> None:
    verdict = ReviewVerdict.objects.filter(ticket=ticket, reviewed_sha=head_sha).order_by("-pk").first()
    if verdict is not None:
        target = f"{verdict.slug}#{verdict.pr_id}"
        headline = f"Nits for {target} were NOT posted: {unread}; {nit_retry_named(ticket)}"
        tell_owner_once_per_refusal_kind(verdict, headline, kind="review-nits-withheld", refusal=unread)


def _attributable_pr_url(ticket: "Ticket", head_sha: str) -> str:
    pr_url = pr_url_for_nits(ticket, head_sha)
    if not pr_url:
        message = "review NIT has no attributable pull request URL"
        raise NitLaneError(message)
    return pr_url


def has_nit_receipts(ticket: "Ticket", pr_url: str, head_sha: str, points: tuple[NitPoint, ...]) -> bool:
    if not points:
        return True
    extra = ticket.extra if isinstance(ticket.extra, dict) else {}
    receipts = extra.get(_RECEIPTS_KEY)
    if not isinstance(receipts, dict):
        return False
    for point in points:
        receipt = receipts.get(nit_point_marker(pr_url, head_sha, point))
        if not isinstance(receipt, dict) or receipt.get("head_sha") != head_sha or not receipt.get("thread_id"):
            return False
    return True


def publish_nits(ticket: "Ticket", pr_url: str, head_sha: str, points: tuple[NitPoint, ...]) -> None:
    if has_nit_receipts(ticket, pr_url, head_sha, points):
        return
    if not pr_url or pr_ref_from_url(pr_url) is None:
        message = "NIT pull request URL is missing or unrecognized"
        raise NitLaneError(message)
    host = get_backend_provider().get_code_host_for_url(get_overlay_for_ticket(ticket), pr_url)
    if host is None:
        message = "NIT pull request host is unavailable"
        raise NitForgeUnreadableError(message)
    receipt = track_nits(host=host, pr_url=pr_url, head_sha=head_sha, points=points)
    if receipt.head_sha != head_sha or len(receipt.thread_ids) != len(points):
        message = "NIT publisher returned a receipt for a different head or point count"
        raise NitLaneError(message)
    ticket.merge_extra(
        merge_into_dicts={
            _RECEIPTS_KEY: {
                nit_point_marker(pr_url, head_sha, point): {"head_sha": head_sha, "thread_id": thread_id}
                for point, thread_id in zip(points, receipt.thread_ids, strict=True)
            }
        }
    )


def carry_nit_publication(
    ticket: "Ticket", *, pr_url: str, from_head: str, to_head: str, points: tuple[NitPoint, ...]
) -> int:
    """Re-key the receipts of *points* and the publication marker from *from_head* to *to_head*.

    The forge threads and follow-up issue are unchanged, so the receipt moves with its head stamp rewritten;
    a pending or failed marker moves too, so the merge retries the publication at the new head. Returns the
    receipts moved.
    """
    extra = ticket.extra if isinstance(ticket.extra, dict) else {}
    receipts = extra.get(_RECEIPTS_KEY)
    publication = extra.get(_PUBLICATION_KEY)
    receipts = receipts if isinstance(receipts, dict) else {}
    publication = publication if isinstance(publication, dict) else {}
    moved: JSONObject = {}
    for point in points:
        receipt = receipts.get(nit_point_marker(pr_url, from_head, point))
        target = nit_point_marker(pr_url, to_head, point)
        if isinstance(receipt, dict) and target not in receipts:
            moved[target] = {**receipt, "head_sha": to_head}
    marker = publication.get(from_head)
    updates: dict[str, JSONObject] = {}
    if moved:
        updates[_RECEIPTS_KEY] = moved
    if marker and to_head not in publication:
        updates[_PUBLICATION_KEY] = {to_head: marker}
    if updates:
        ticket.merge_extra(merge_into_dicts=updates)
    return len(moved)
