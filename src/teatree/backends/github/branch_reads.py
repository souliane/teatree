"""Which of a repository's branches under a prefix carry commits no merged pull request shipped."""

from urllib.parse import quote

from teatree.backends.github.api import api_get, api_get_paginated
from teatree.backends.github.default_branch import default_branch_of
from teatree.backends.types import dig
from teatree.types import RawAPIDict


def _commits_ahead(comparison: object, *, repo: str) -> list[tuple[str, int]]:
    """A comparison that lists fewer commits than it counts cannot prove anything."""
    ahead = comparison.get("ahead_by") if isinstance(comparison, dict) else None
    commits = comparison.get("commits", []) if isinstance(comparison, dict) and ahead else []
    readable = isinstance(commits, list) and all(
        isinstance(c, dict) and isinstance(c.get("sha"), str) and isinstance(c.get("parents"), list) for c in commits
    )
    if not isinstance(ahead, int) or not readable or len(commits) != ahead:
        msg = f"GitHub {repo} returned an invalid branch comparison"
        raise TypeError(msg)
    return [(commit["sha"], len(commit["parents"])) for commit in commits]


def merged_pulls_for_commit(*, repo: str, sha: str, token: str) -> list[RawAPIDict]:
    """The merged pull requests associated with this commit, after every page has been read."""
    pulls = api_get_paginated(f"repos/{repo}/commits/{sha}/pulls?per_page=100", token=token, strict=True)
    merged = []
    for pull in pulls:
        if "merged_at" in pull and pull["merged_at"] is None:
            continue
        if not isinstance(stamp := pull.get("merged_at"), str) or not stamp:
            msg = f"GitHub {repo} returned an invalid pull request merge timestamp"
            raise TypeError(msg)
        merged.append(pull)
    return merged


def list_unshipped_branches(*, repo: str, prefix: str, token: str) -> list[str]:
    from teatree.core.review.branch_shipped import branch_shipped

    if not (default := default_branch_of(repo, token=token)):
        msg = f"GitHub {repo} has no readable default branch"
        raise TypeError(msg)
    unshipped = []
    refs = f"repos/{repo}/git/matching-refs/heads/{quote(prefix, safe='')}?per_page=100"
    for ref in api_get_paginated(refs, token=token, strict=True):
        full_name, sha = ref.get("ref"), dig(ref, "object", "sha")
        if not isinstance(full_name, str) or not full_name.startswith("refs/heads/") or not isinstance(sha, str):
            msg = f"GitHub {repo} returned an invalid branch ref"
            raise TypeError(msg)
        if not (name := full_name.removeprefix("refs/heads/")).startswith(prefix):
            continue
        commits = _commits_ahead(
            api_get(f"repos/{repo}/compare/{quote(default, safe='')}...{sha}", token=token), repo=repo
        )
        shipped = branch_shipped(
            commits, lambda commit: bool(merged_pulls_for_commit(repo=repo, sha=commit, token=token))
        )
        if commits and not shipped:
            unshipped.append(name)
    return unshipped
