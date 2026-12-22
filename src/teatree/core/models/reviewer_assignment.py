"""The identity a review of a head is assigned: a head with a standing HOLD gets one no hold's reviewer carries."""

from django.apps import apps

from teatree.core.models.reviewer_lanes import assigned_reviewer_identity


def assigned_reviewer_identity_at(*, slug: str, pr_id: int, head_sha: str) -> str:
    """The identity a review of *head_sha* is assigned; standing holds get one no hold's reviewer carries."""
    base = assigned_reviewer_identity(pr_id)
    if not head_sha:
        return base
    holds = apps.get_model("core", "ReviewVerdict").objects.unreconciled_holds_at(
        slug=slug, pr_id=pr_id, head_sha=head_sha
    )
    return f"{base}-answered-{max(hold.pk for hold in holds)}" if holds else base
