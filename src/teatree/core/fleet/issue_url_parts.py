"""The repository name, owner/repo slug and forge host a forge issue or pull request URL names."""

from urllib.parse import urlparse

from teatree.utils import git_remote
from teatree.utils.url_slug import pr_ref_from_url, slug_from_issue_or_pr_url


def repo_name_from_issue_url(issue_url: str) -> str:
    """The bare repo name from a forge issue/PR URL (``…/owner/repo/issues/N`` → ``repo``)."""
    return owner_repo_from_issue_url(issue_url).rsplit("/", 1)[-1]


def owner_repo_from_issue_url(issue_url: str) -> str:
    """The ``owner/repo`` (or ``group/sub/repo``) slug from a forge issue/PR URL.

    Resolved through the tree's ONE forge-URL parser, which also knows
    ``/-/work_items/<n>``, the alias a forge serves the SAME object under.
    """
    url = issue_url if "://" in issue_url else f"https://{issue_url}"
    if slug := slug_from_issue_or_pr_url(urlparse(url).path):
        return slug
    # `owner/repo/merge_requests/<n>` — a self-hosted spelling with no `/-/`, which the
    # issue-or-PR parser declines and the PR-ref one accepts. Kept so no shape the
    # substring list resolved stops resolving.
    ref = pr_ref_from_url(url)
    return ref.slug if ref is not None else ""


def host_from_issue_url(issue_url: str) -> str:
    """The forge host an issue/PR URL lives on (``gitlab.com``), or ``""``."""
    remainder = issue_url.split("://", 1)[-1]
    # An issue URL always carries a path, so a bare token is no URL rather than a host.
    return git_remote.host_from_remote(f"https://{remainder}") if "/" in remainder else ""
