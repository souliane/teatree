"""The repositories and requests the instance leaves to another team."""

from teatree.backends.gitlab.forge_users import is_bot_account
from teatree.config.repos_row import RepoAction
from teatree.core.review.forge_actors import is_pin_or_release_mr, is_renovate_mr
from teatree.types import RawAPIDict


def devops_exclusion(slug: str, merge_request: RawAPIDict) -> str:
    """Why the factory leaves this merge request alone."""
    if is_bot_account(merge_request.get("author")) and not is_renovate_mr(merge_request):
        return "a release bot opened it"
    return merge_exclusion(slug, merge_request)


def merge_exclusion(slug: str, merge_request: RawAPIDict, *, forge: str = "gitlab") -> str:
    """Why the factory does not merge *merge_request* of *slug*: another team's repository or request."""
    if reason := RepoAction.MERGE_UNATTENDED.refusal(slug, forge=forge):
        return reason
    if is_pin_or_release_mr(merge_request):
        return "it is a pin or release request"
    return ""


def review_exclusion(merge_request: RawAPIDict) -> str:
    """Why the factory leaves *merge_request* unreviewed, else ``""``: a release or version-pin request is theirs."""
    return "it is a pin or release request" if is_pin_or_release_mr(merge_request) else ""
