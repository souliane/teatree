"""A GitHub repository's default branch, as its metadata names it."""

from teatree.backends.github.api import api_get


def default_branch_of(repo: str, *, token: str) -> str:
    """The default branch of *repo*, or ``""`` when its metadata names none; each caller refuses in its own terms."""
    metadata = api_get(f"repos/{repo}", token=token)
    branch = metadata.get("default_branch") if isinstance(metadata, dict) else None
    return branch if isinstance(branch, str) else ""
