"""GitHub half of the ``t3 review run`` review-shape audit.

The result is the same :class:`~teatree.cli.review.run.ReviewRunResult` the GitLab half builds (same keys, same
complexity classifier, same findings catalog), so a reviewer reads one contract whichever forge the URL names. Reads
go through the GitHub host the URL's read token builds: the bot token, else the App's published read token.
"""

from teatree.backends.github.client import GitHubCodeHost
from teatree.cli.review.run import (
    JSONObject,
    ReviewRunResult,
    _classify_complexity,
    _DiffStats,
    _gather_findings,
    _ReviewRunAPIError,
    _ReviewState,
)
from teatree.core.backend_protocols import PrOpenState
from teatree.core.forge_host_factory import code_host_for_url
from teatree.core.intake.forge_payload import author_of
from teatree.core.models.live_post_approval import canonical_mr_scope
from teatree.core.review.standing_reviews import is_approval, is_draft, standing_reviews
from teatree.url_classify import repo_and_iid
from teatree.utils.run import CommandFailedError

_SKIPPED = {PrOpenState.MERGED: "skipped_merged", PrOpenState.CLOSED: "skipped_closed"}


def diff_stats_from_files(files: list[JSONObject]) -> _DiffStats:
    """GitHub's ``pulls/{n}/files`` counts as given: a file whose patch GitHub omits still counts its lines."""
    additions = sum(added for entry in files if isinstance(added := entry.get("additions"), int))
    deletions = sum(removed for entry in files if isinstance(removed := entry.get("deletions"), int))
    touched = tuple(name for entry in files if isinstance(name := entry.get("filename"), str) and name)
    return _DiffStats(files=len(files), additions=additions, deletions=deletions, touched=touched)


def review_state_from_reviews(reviews: list[JSONObject], *, unresolved: int) -> _ReviewState:
    """GitLab's counts from GitHub's reviews: a ``PENDING`` one is a draft note; a latest word of approval approves."""
    drafts = sum(is_draft(entry) for entry in reviews)
    approvers = tuple(
        author_of(review) for login, review in standing_reviews(reviews).items() if login and is_approval(review)
    )
    return _ReviewState(
        open_discussions=unresolved, draft_notes=drafts, approvals=len(approvers), approved_by=approvers
    )


def audit_github_pr(url: str) -> ReviewRunResult:
    """The audit of a GitHub pull request; an unknown live state is a failed read, never an open pull request."""
    if (parsed := repo_and_iid(url)) is None:
        msg = "bad_url"
        raise ValueError(msg)
    repo, number = parsed
    if not isinstance(host := code_host_for_url(url), GitHubCodeHost):
        msg = f"no bot token and no App read token reads {repo}"
        raise _ReviewRunAPIError(msg)
    try:
        if (open_state := host.get_pr_open_state(pr_url=url)) is PrOpenState.UNKNOWN:
            msg = f"could not read the live state of {repo}#{number}"
            raise _ReviewRunAPIError(msg)
        diff = diff_stats_from_files(host.get_pr_diff(repo=repo, pr_iid=number))
        unresolved = host.get_mr_approvals(repo=repo, pr_iid=number)["unresolved_resolvable"]
        state = review_state_from_reviews(host.list_pr_reviews(repo=repo, pr_iid=number), unresolved=unresolved)
    except CommandFailedError as exc:
        msg = f"GitHub refused the audit of {repo}#{number}: {exc}"
        raise _ReviewRunAPIError(msg) from exc
    complexity = _classify_complexity(files=diff.files, additions=diff.additions, deletions=diff.deletions)
    findings = _gather_findings(
        complexity=complexity, files=diff.files, touched_paths=diff.touched, drafts=state.draft_notes
    )
    verdict = _SKIPPED.get(open_state) or state.verdict(findings)
    return ReviewRunResult(
        mr=canonical_mr_scope(url),
        forge="github",
        url=url,
        diff=diff,
        complexity=complexity,
        state=state,
        findings=findings,
        verdict=verdict,
    )
