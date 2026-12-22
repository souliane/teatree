"""An admin's decision about one revision of the scoring recipe."""

import hashlib

from teatree.core.models.deferred_question import DeferredQuestion

APPROVE = "Approve"
RECIPE_APPROVAL_PREFIX = "recipe-approval:"


def approval_key(recipe_sha: str) -> str:
    """A namespaced 64-char dedup key so exactly one approval question exists per sha."""
    return hashlib.sha256(f"recipe_approval:{recipe_sha}".encode()).hexdigest()


def recipe_approved(recipe_sha: str) -> bool:
    return (
        DeferredQuestion.answered_by_admin([APPROVE])
        .filter(
            audience=DeferredQuestion.Audience.ADMIN_QUESTION,
            dedupe_marker__in=("", f"{RECIPE_APPROVAL_PREFIX}{recipe_sha}"),
            options_hash=approval_key(recipe_sha),
        )
        .exists()
    )
