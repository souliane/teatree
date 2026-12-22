"""Whether a GitHub pull request is approved at its current head: an approval of exactly the commit it now shows.

GitHub's own review decision must say approved (every required review is in), and someone other than the author, not
another account's bot, must have approved that very commit; a review of an older commit does not count.
"""

from collections.abc import Iterable

from teatree.backends.github import pr_reads
from teatree.backends.github.api import api_get, api_get_paginated
from teatree.backends.github.branch_reads import merged_pulls_for_commit
from teatree.backends.github.pull_detail import pull_detail, votes_at_head
from teatree.backends.types import dig
from teatree.core.backend_protocols import approval_granted
from teatree.core.intake.forge_payload import login_of
from teatree.core.publishing.forge_head import ForgeHead, ForgeHeadUnreadableError, independent_approvers
from teatree.utils.run import CommandFailedError


def read_forge_head(
    slug: str, number: int, *, token: str, factory_logins: Iterable[str], own_logins: set[str]
) -> ForgeHead:
    pull = api_get(f"repos/{slug}/pulls/{number}", token=token)
    if not isinstance(pull, dict):
        msg = f"GitHub answered {slug}#{number} with no pull request"
        raise ForgeHeadUnreadableError(msg)
    detail = pull_detail(pull)
    if not (head := str(detail["sha"])):
        msg = f"{slug}#{number} names no head commit"
        raise ForgeHeadUnreadableError(msg)
    reviews = api_get_paginated(f"repos/{slug}/pulls/{number}/reviews?per_page=100", token=token, strict=True)
    votes = votes_at_head(reviews, head)
    author = login_of(pull.get("user"))
    return ForgeHead(
        head,
        votes=votes,
        approved_at_head=approval_granted(pr_reads.approval_state(repo=slug, pr_iid=number, token=token))
        and bool(independent_approvers(votes, author, factory_logins)),
        merged=detail["state"] == "merged",
        closed=detail["state"] == "closed",
        own_approval_at_head=not {login.casefold() for login in own_logins}.isdisjoint(
            vote.login for vote in votes if vote.current and vote.login
        ),
        # GitHub's thread listing names no comment author, so whether a point is already ours is not known here.
        threads=None,
    )


def approved_merge_at(slug: str, branch: str, sha: str, *, token: str) -> bool:
    if not token:
        return False
    try:
        for pull in merged_pulls_for_commit(repo=slug, sha=sha, token=token):
            number = pull.get("number")
            if (
                type(number) is int
                and pull.get("merge_commit_sha") == sha
                and dig(pull, "base", "ref") == branch
                and dig(pull, "base", "repo", "full_name") == slug
            ):
                head = read_forge_head(slug, number, token=token, factory_logins=(), own_logins=set())
                if head.merged and head.approved_at_head and head.head_sha == dig(pull, "head", "sha"):
                    return True
    except (CommandFailedError, ForgeHeadUnreadableError, KeyError, TypeError, ValueError):
        return False
    return False
