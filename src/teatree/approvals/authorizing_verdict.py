from teatree.core.models import ReviewVerdict


def passing_verdict_at(*, slug: str, pr_id: int, head_sha: str) -> ReviewVerdict | None:
    at_head = ReviewVerdict.objects.verdicts_at(slug=slug, pr_id=pr_id, head_sha=head_sha)
    return next((verdict for verdict in at_head if verdict.is_merge_safe()), None)


def authorizing_verdict_at(*, slug: str, pr_id: int, head_sha: str) -> ReviewVerdict | None:
    speaking = ReviewVerdict.objects.speaking_verdict_at(slug=slug, pr_id=pr_id, head_sha=head_sha)
    return speaking if speaking is not None and speaking.is_merge_safe() else None
