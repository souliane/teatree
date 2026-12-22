"""The project an issue URL names and the per-repo branches of a ``--repos`` string."""

from urllib.parse import urlparse

from teatree.utils.url_slug import slug_from_issue_or_pr_url


def issue_url_slug(issue_url: str) -> str:
    """Return the ``owner/repo`` (or ``group/sub/repo``) slug for *issue_url*.

    Recognises GitHub ``/<owner>/<repo>/issues|pull/<n>`` and GitLab
    ``/<path>/-/issues|work_items/<iid>`` web URLs. Returns ``""`` for a
    blank or unrecognised URL.
    """
    if not issue_url:
        return ""
    path = urlparse(issue_url).path
    return slug_from_issue_or_pr_url(path)


def parse_repo_branch_map(repos: str) -> dict[str, str]:
    """Per-repo branch overrides parsed from the ``--repos`` string.

    A token of the form ``repo:branch`` maps that repo to its own branch;
    a bare ``repo`` token contributes nothing (the repo falls back to the
    ticket's shared ``extra['branch']`` in the provisioner). A branch value
    may itself contain ``:`` (rare), so only the FIRST ``:`` splits repo from
    branch. Returns an empty dict when no token carries a branch.
    """
    pairs: dict[str, str] = {}
    for token in repos.split(","):
        repo, sep, branch = token.strip().partition(":")
        if sep and repo.strip() and branch.strip():
            pairs[repo.strip()] = branch.strip()
    return pairs
