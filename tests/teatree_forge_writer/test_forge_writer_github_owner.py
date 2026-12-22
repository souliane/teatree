"""A person's own GitHub pull request merges on their order where no review is required; any other needs approval."""

import pytest

from teatree.forge_writer.github_owner import GitHubLiveMergeRequest
from teatree.forge_writer.owner_gate import OwnMergeOnOrderGates, github_head_gates
from teatree.forge_writer.owner_request import MERGE_SAFE, ClearReceipt, OwnerRequest, Receipts, ReviewReceipt, Verb
from teatree.forge_writer.owner_verbs import github_endpoint
from teatree.forge_writer.policy import Admitted
from tests._github_api_fake import TOKEN, FakeGitHub

REPO = "example-owner/example-repo"
HEAD = "c" * 40
PERSON = "example-person"
APP = "example-app[bot]"


def _live(*, author: str, required: int | None, approved_by: tuple[str, ...] = ()) -> GitHubLiveMergeRequest:
    return GitHubLiveMergeRequest(
        detail={"state": "opened", "draft": False, "sha": HEAD, "author": {"username": author}},
        pipelines=[{"id": 0, "sha": HEAD, "status": "success", "source": "push"}],
        discussions=[],
        approvals={"required_reviews": required},
        reviews=[{"user": {"login": login}, "state": "APPROVED", "commit_id": HEAD} for login in approved_by],
    )


def _first_refusal(live: GitHubLiveMergeRequest) -> tuple[type, str]:
    request = OwnerRequest(Verb.MERGE, REPO, 12, HEAD, "operator", forge="github")
    stored = Receipts(
        ReviewReceipt(1, MERGE_SAFE, HEAD, "cold-reviewer-independent"),
        ClearReceipt(2, HEAD, live=True),
        admin_approval="given",
    )
    gates = github_head_gates(live, request, PERSON, stored, frozenset())
    return type(gates), gates.first_refusal()


@pytest.mark.parametrize(
    ("live", "gates", "refusal"),
    [
        (_live(author=PERSON, required=0), OwnMergeOnOrderGates, ""),
        (_live(author=PERSON, required=1), OwnMergeOnOrderGates, "require 1 approving review(s), and GitHub bars"),
        (_live(author=PERSON, required=None), OwnMergeOnOrderGates, "could not be read, so no review may be skipped"),
        (_live(author=APP, required=1, approved_by=(PERSON,)), None, ""),
        (_live(author=APP, required=1), None, "not approved by an account other than its author"),
    ],
    ids=[
        "own-pull-request-no-review-required",
        "own-pull-request-review-required",
        "own-pull-request-rules-unreadable",
        "app-authored-approved-at-head",
        "app-authored-not-approved",
    ],
)
def test_the_personal_mode_merge_rule(live: GitHubLiveMergeRequest, gates: type | None, refusal: str) -> None:
    kind, first = _first_refusal(live)

    assert (kind is gates) if gates else (kind is not OwnMergeOnOrderGates)
    assert refusal in first if refusal else first == ""


def test_an_approval_of_an_older_head_or_one_withdrawn_does_not_count_at_the_head() -> None:
    live = GitHubLiveMergeRequest(
        detail={"sha": HEAD, "author": {"username": APP}},
        pipelines=[],
        discussions=[],
        approvals={},
        reviews=[
            {"user": {"login": "older"}, "state": "APPROVED", "commit_id": "d" * 40},
            {"user": {"login": "withdrawn"}, "state": "APPROVED", "commit_id": HEAD},
            {"user": {"login": "withdrawn"}, "state": "DISMISSED", "commit_id": HEAD},
            {"user": {"login": "current"}, "state": "APPROVED", "commit_id": HEAD},
            {"user": {"login": "current"}, "state": "COMMENTED", "commit_id": HEAD},
        ],
    )

    assert live.approvers_at_head() == {"current"}


_ONE_PASSED_CHECK = {
    "contexts": {
        "pageInfo": {"hasNextPage": False},
        "nodes": [{"__typename": "StatusContext", "context": "ci", "state": "SUCCESS"}],
    }
}


def test_the_live_read_is_github_s_answers_in_the_shape_the_gates_read() -> None:
    pull_request = {
        "baseRefName": "main",
        "headRefOid": HEAD,
        "commits": {"nodes": [{"commit": {"oid": HEAD, "statusCheckRollup": _ONE_PASSED_CHECK}}]},
        "reviewThreads": {
            "pageInfo": {"hasNextPage": False},
            "nodes": [{"id": "thread-1", "isResolved": False}, {"id": "thread-2", "isResolved": True}],
        },
    }
    fake = FakeGitHub(graphql=lambda _query, _variables: {"data": {"repository": {"pullRequest": pull_request}}})
    pull = {"state": "open", "draft": False, "merged": False, "head": {"sha": HEAD}, "base": {"ref": "main"}}
    fake.answer("GET", f"/repos/{REPO}/pulls/12", pull | {"user": {"login": PERSON}, "title": "feat: x", "body": None})
    fake.answer("GET", f"/repos/{REPO}/pulls/12/reviews?per_page=100", [])
    fake.answer(
        "GET",
        f"/repos/{REPO}/rules/branches/main",
        [{"type": "pull_request", "parameters": {"required_approving_review_count": 0}}],
    )

    with fake.serving():
        live = GitHubLiveMergeRequest.read(REPO, 12, TOKEN)

    assert (live.head, live.author, live.required_reviews) == (HEAD, PERSON, 0)
    assert live.detail["state"] == "opened"
    assert live.pipelines == [{"id": 0, "sha": HEAD, "status": "success", "source": "push"}]
    assert len(live.discussions) == 1


@pytest.mark.parametrize(
    ("verb", "expected"),
    [("merge", ("PUT", f"repos/{REPO}/pulls/12/merge")), ("approve", ("POST", f"repos/{REPO}/pulls/12/reviews"))],
)
def test_a_person_s_act_goes_to_the_pull_request_s_own_endpoint(verb: str, expected: tuple[str, str]) -> None:
    assert github_endpoint(Admitted(kind=verb, project_ref=REPO, item="pulls/12", lane="owner"), verb) == expected
