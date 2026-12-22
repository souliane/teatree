"""The merge-safe review a receipt carries for a head, read from the control database."""

from teatree.core.models import ReviewVerdict
from teatree.forge_writer.owner_request import MERGE_SAFE, ReviewReceipt
from teatree.utils.url_slug import pr_ref_from_url


def speaking_review_receipt(project: str, iid: int, head: str) -> ReviewReceipt | None:
    verdict = ReviewVerdict.objects.speaking_verdict_at(slug=project, pr_id=iid, head_sha=head)
    if verdict is None or not verdict.is_merge_safe():
        return None
    return ReviewReceipt(verdict.pk, MERGE_SAFE, head, verdict.reviewer_identity)


def target_review_receipt(url: str, head: str) -> ReviewReceipt | None:
    ref = pr_ref_from_url(url)
    if ref is None:
        return None
    at_head = [verdict for verdict in ReviewVerdict.objects.for_review_target(ref) if not verdict.is_stale_at(head)]
    speaking = ReviewVerdict.objects.speaking_verdicts_at(
        slug=ref.slug, pr_id=ref.pr_id, head_sha=head, at_head=at_head
    )
    verdict = next((row for row in speaking if row.is_merge_safe()), None)
    return None if verdict is None else ReviewReceipt(verdict.pk, MERGE_SAFE, head, verdict.reviewer_identity)


def review_receipt(project: str, iid: int, head: str) -> ReviewReceipt | None:
    verdicts = ReviewVerdict.objects.verdicts_at(slug=project, pr_id=iid, head_sha=head)
    if ReviewVerdict.objects.unreconciled_holds_at(slug=project, pr_id=iid, head_sha=head, at_head=verdicts):
        return None
    passing = next((verdict for verdict in verdicts if verdict.is_merge_safe()), None)
    return None if passing is None else ReviewReceipt(passing.pk, MERGE_SAFE, head, passing.reviewer_identity)
