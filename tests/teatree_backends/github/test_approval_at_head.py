"""Whether a GitHub pull request is approved at its head, read through GitHub's REST and GraphQL answers in memory.

Repositories, people and commits are invented.
"""

from contextlib import AbstractContextManager
from unittest.mock import patch

import pytest
from django.apps import apps

from teatree.backends.github import GitHubCodeHost, approval_at_head, forge_head_reader
from teatree.backends.github.approval_at_head import read_forge_head
from teatree.cli.review.run_github import review_state_from_reviews
from teatree.core.backend_protocols import ReviewState
from teatree.core.publishing import forge_head
from teatree.core.publishing.forge_head import ForgeHeadUnreadableError
from teatree.types import RawAPIDict
from tests._github_api_fake import TOKEN, FakeGitHub

SLUG = "example-owner/example-repo"
URL = f"https://github.com/{SLUG}/pull/7"
HEAD, OLDER = "a" * 40, "b" * 40
AUTHOR, REVIEWER, FACTORY = "example-author", "example-reviewer", "factory-bot"


def _review(login: str, commit: str, *, state: str = "APPROVED", kind: str = "User") -> RawAPIDict:
    return {"user": {"login": login, "type": kind}, "state": state, "commit_id": commit}


def _serving(
    *,
    author: str = AUTHOR,
    decision: str = "APPROVED",
    reviews: list[RawAPIDict],
    merged: bool = False,
    merge_sha: str = "",
) -> AbstractContextManager[FakeGitHub]:
    def graphql(query: str, _variables: dict[str, object]) -> object:
        if "reviewThreads" in query:
            threads = {"pageInfo": {"hasNextPage": False}, "nodes": []}
            return {"data": {"repository": {"pullRequest": {"reviewThreads": threads}}}}
        nodes = [{"author": {"login": review["user"]["login"]}, "state": review["state"]} for review in reviews]
        pull = {"reviewDecision": decision, "baseRefName": "main", "reviews": {"pageInfo": {"hasNextPage": False}}}
        pull["reviews"]["nodes"] = nodes
        return {"data": {"repository": {"pullRequest": pull}}}

    fake = FakeGitHub(graphql=graphql)
    pull = {
        "number": 7,
        "state": "closed" if merged else "open",
        "merged": merged,
        "html_url": URL,
        "user": {"login": author, "type": "User"},
        "head": {"sha": HEAD, "ref": "example-branch"},
        "base": {"ref": "main", "repo": {"full_name": SLUG}},
    }
    if merge_sha:
        fake.answer(
            "GET",
            f"/repos/{SLUG}/commits/{merge_sha}/pulls?per_page=100",
            [{**pull, "merge_commit_sha": merge_sha, "merged_at": "2026-01-01T10:00:00Z"}],
        )
    fake.answer("GET", f"/repos/{SLUG}/pulls/7", pull)
    fake.answer("GET", f"/repos/{SLUG}/pulls/7/reviews?per_page=100", reviews)
    fake.answer("GET", f"/repos/{SLUG}/rules/branches/main", [])
    return fake.serving()


@pytest.mark.parametrize(
    ("author", "decision", "reviews", "approved", "ours"),
    [
        (AUTHOR, "APPROVED", [_review(REVIEWER, HEAD)], True, False),
        (AUTHOR, "APPROVED", [_review(REVIEWER, HEAD), _review(REVIEWER, HEAD, state="PENDING")], True, False),
        (AUTHOR, "APPROVED", [_review(REVIEWER, OLDER)], False, False),
        (AUTHOR, "REVIEW_REQUIRED", [_review(REVIEWER, HEAD)], False, False),
        (AUTHOR, "APPROVED", [_review("another-app[bot]", HEAD, kind="Bot")], False, False),
        (
            AUTHOR,
            "APPROVED",
            [_review(REVIEWER, HEAD), _review(REVIEWER, HEAD, state="CHANGES_REQUESTED")],
            False,
            False,
        ),
        (AUTHOR, "APPROVED", [_review(FACTORY, HEAD)], True, True),
        (FACTORY, "APPROVED", [_review(FACTORY, HEAD)], False, True),
    ],
    ids=[
        "approved-at-head",
        "pending-review-leaves-standing-approval",
        "approved-an-older-commit",
        "github-still-wants-a-review",
        "another-bot-approved",
        "approval-withdrawn",
        "factory-approved-another-s-work",
        "factory-approved-its-own-work",
    ],
)
def test_a_pull_request_is_approved_at_head_only_by_an_independent_approval_of_that_very_commit(
    author: str, decision: str, reviews: list[RawAPIDict], *, approved: bool, ours: bool
) -> None:
    with _serving(author=author, decision=decision, reviews=reviews):
        head = read_forge_head(SLUG, 7, token=TOKEN, factory_logins=[FACTORY], own_logins={FACTORY})

    assert (head.head_sha, head.approved_at_head, head.own_approval_at_head) == (HEAD, approved, ours)
    assert (head.merged, head.closed, head.threads) == (False, False, None)


def test_a_merged_pull_request_says_so() -> None:
    with _serving(reviews=[], merged=True):
        head = read_forge_head(SLUG, 7, token=TOKEN, factory_logins=(), own_logins=set())

    assert (head.merged, head.closed) == (True, False)


@pytest.mark.parametrize("state", ["", None, "SUPERSEDED"])
def test_an_unreadable_later_review_cannot_preserve_an_earlier_approval(state: str | None) -> None:
    reviews = [_review(REVIEWER, HEAD), {**_review(REVIEWER, HEAD), "state": state}]
    with _serving(reviews=reviews):
        head = read_forge_head(SLUG, 7, token=TOKEN, factory_logins=(), own_logins=set())

    assert not head.approved_at_head


def test_an_unreadable_later_review_leaves_the_reviewer_state_unread() -> None:
    reviews = [_review(REVIEWER, HEAD), _review(REVIEWER, HEAD, state="")]
    with _serving(reviews=reviews), pytest.raises(ValueError, match="unreadable review"):
        GitHubCodeHost(token=TOKEN).get_review_state(pr_url=URL, reviewer=REVIEWER)


def test_an_unreadable_later_review_leaves_the_approval_count_unread() -> None:
    reviews = [_review(REVIEWER, HEAD), _review(REVIEWER, HEAD, state="")]
    with _serving(reviews=reviews):
        state = GitHubCodeHost(token=TOKEN).get_mr_approvals(repo=SLUG, pr_iid=7)

    assert "count" not in state


def test_a_malformed_review_commit_leaves_the_vote_timing_unknown() -> None:
    with _serving(reviews=[_review(REVIEWER, "unreadable")]):
        head = read_forge_head(SLUG, 7, token=TOKEN, factory_logins=(), own_logins=set())

    assert not head.approved_at_head
    assert len(head.votes) == 1
    assert head.votes[0].current is None


def test_github_counts_one_standing_approval_per_login_regardless_of_capitalization() -> None:
    with _serving(reviews=[_review(REVIEWER, HEAD), _review(REVIEWER.upper(), HEAD)]):
        state = GitHubCodeHost(token=TOKEN).get_mr_approvals(repo=SLUG, pr_iid=7)
    assert state["count"] == 1


def test_deploy_merge_evidence_uses_the_standing_vote_at_the_linked_head() -> None:
    reviews = [_review(REVIEWER, HEAD), _review(REVIEWER, HEAD, state="PENDING")]
    with _serving(merged=True, merge_sha=OLDER, reviews=reviews):
        assert approval_at_head.approved_merge_at(SLUG, "main", OLDER, token=TOKEN)


def test_the_forge_state_and_review_audit_both_keep_a_standing_approval() -> None:
    reviews = [_review(REVIEWER, HEAD), _review(REVIEWER, HEAD, state="PENDING")]
    with _serving(reviews=reviews):
        state = GitHubCodeHost(token=TOKEN).get_review_state(pr_url=URL, reviewer=REVIEWER)
    audit = review_state_from_reviews(reviews, unresolved=0)

    assert (state, audit.approved_by, audit.draft_notes) == (ReviewState.APPROVED, (REVIEWER,), 1)


def test_the_backends_app_reads_a_github_head_with_the_url_s_read_token_and_refuses_without_one() -> None:
    apps.get_app_config("backends").ready()
    identities = {"declared_identities_for_url": lambda _url: [FACTORY], "self_identity_set": lambda _url: {FACTORY}}

    with patch.multiple(forge_head_reader, **identities):
        with (
            _serving(reviews=[_review(REVIEWER, HEAD)]),
            patch.object(forge_head_reader, "code_host_for_url", return_value=GitHubCodeHost(token=TOKEN)),
        ):
            assert forge_head.read_forge_head(URL).approved_at_head is True
        with (
            patch.object(forge_head_reader, "code_host_for_url", return_value=None),
            pytest.raises(ForgeHeadUnreadableError, match="no bot token and no App read token"),
        ):
            forge_head.read_forge_head(URL)
        with (
            FakeGitHub().serving(),
            patch.object(forge_head_reader, "code_host_for_url", return_value=GitHubCodeHost(token=TOKEN)),
            pytest.raises(ForgeHeadUnreadableError),
        ):
            forge_head.read_forge_head(URL)


def test_a_url_of_no_forge_s_merge_or_pull_request_is_unreadable() -> None:
    apps.get_app_config("backends").ready()

    with pytest.raises(ForgeHeadUnreadableError, match="no merge or pull request"):
        forge_head.read_forge_head("https://example.com/team/project")
