"""The GitHub code host against recorded REST and GraphQL answers: reads answer, unread reads fail closed.

Every answer is served in memory through the pooled forge session (:mod:`tests._github_api_fake`); ids, logins and
repositories are invented.
"""

import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote_plus

import pytest

from teatree.backends.errors import IssueNotFoundError
from teatree.backends.github import GitHubCodeHost
from teatree.backends.github.api import api_graphql
from teatree.backends.github.ci_rollup import rollup_state
from teatree.backends.github.merge_reads import MERGE_REFUSED
from teatree.backends.github.pull_graphql import rollup_of
from teatree.core.backend_protocols import (
    CHANGED_PATHS_UNAVAILABLE,
    HEAD_SHA_UNREADABLE,
    ROLLUP_QUERY_FAILED,
    DraftState,
    IssueCloseReason,
    MergeConflictState,
    PrMergeState,
    PrMessage,
    PrReview,
)
from teatree.core.intake.factory_admission import assigned_alone_to
from teatree.core.intake.forge_payload import web_url_of
from teatree.core.models.ticket import Ticket
from teatree.core.models.ticket_external_review import ReviewDeclined, schedule_external_review
from teatree.core.models.ticket_review_admission import SKIP_REASON_KEY, UNREADABLE_REASON
from teatree.core.review.posted_threads import REVIEW_MARKER_PREFIX
from teatree.core.send_proxy import OutboundBlockedError
from teatree.deployment_mode import MODE_SETTING
from teatree.types import RawAPIDict
from teatree.utils.run import CommandFailedError
from tests._declared_repos import declare, entry
from tests._github_api_fake import TOKEN, FakeGitHub
from tests._owner_aliases import register_owner_aliases
from tests.teatree_core.models.test_review_daily_cap import Forge, freeze_time

SLUG = "acme/widget"
_GIT = shutil.which("git") or "git"
BOT = "factory-bot"
HEAD = "a" * 40
MERGED = "b" * 40
PULL = f"/repos/{SLUG}/pulls/7"
ISSUE_URL = f"https://github.com/{SLUG}/issues/41"
PR_URL = f"https://github.com/{SLUG}/pull/7"
OPEN_PULL = {
    "number": 7,
    "html_url": PR_URL,
    "url": f"https://api.github.com{PULL}",
    "state": "open",
    "merged": False,
    "draft": False,
    "mergeable": True,
    "title": "Export the last row",
    "body": "## Why\n\nThe export dropped it.",
    "user": {"login": "pr-author", "type": "User"},
    "labels": [{"name": "factory::box-a"}],
    "head": {"sha": HEAD, "ref": "fix/export", "repo": {"full_name": SLUG}},
    "base": {"ref": "main", "repo": {"full_name": SLUG}},
}


def _host() -> GitHubCodeHost:
    return GitHubCodeHost(token=TOKEN)


def _search(terms: str) -> str:
    return f"/search/issues?q={quote_plus(terms)}&per_page=100"


def test_an_assigned_github_issue_reaches_intake_as_assigned_to_the_factory() -> None:
    item = {
        "number": 41,
        "url": f"https://api.github.com/repos/{SLUG}/issues/41",
        "html_url": ISSUE_URL,
        "assignees": [{"login": BOT}],
        "labels": [{"name": "bug"}],
    }
    fake = FakeGitHub()
    fake.answer("GET", _search(f"is:issue is:open assignee:{BOT} repo:{SLUG}"), {"total_count": 1, "items": [item]})

    with fake.serving():
        [issue] = _host().list_assigned_issues(assignee=BOT, repo_slugs=(SLUG,))

    assert (web_url_of(issue), assigned_alone_to(issue, {BOT})) == (ISSUE_URL, True)


def test_a_search_reads_every_page_and_refuses_a_partial_sample() -> None:
    fake = FakeGitHub()
    page_two = "https://api.github.com/search/issues?q=x&page=2"
    target = _search(f"is:pr is:open review-requested:{BOT}")
    fake.answer(
        "GET", target, {"total_count": 2, "items": [{"number": 1}]}, headers={"link": f'<{page_two}>; rel="next"'}
    )
    fake.answer("GET", "/search/issues?q=x&page=2", {"total_count": 2, "items": [{"number": 2}]})

    with fake.serving():
        assert [hit["number"] for hit in _host().list_review_requested_prs(reviewer=BOT)] == [1, 2]
        fake.answer("GET", target, {"total_count": 9, "incomplete_results": True, "items": []})
        with pytest.raises(ValueError, match="incomplete results"):
            _host().list_review_requested_prs(reviewer=BOT)


def test_pagination_stays_on_the_api_host() -> None:
    fake = FakeGitHub()
    elsewhere = "https://elsewhere.example/repos/acme/widget/issues/7/comments?page=2"
    fake.answer(
        "GET",
        f"/repos/{SLUG}/issues/7/comments?per_page=100",
        [{"id": 1}],
        headers={"link": f'<{elsewhere}>; rel="next"'},
    )

    with fake.serving(), pytest.raises(CommandFailedError, match="pagination crossed forge host"):
        _host().list_pr_comments(repo=SLUG, pr_iid=7)


def test_a_failure_names_its_status_and_rate_limit_and_only_404_reads_as_gone() -> None:
    fake = FakeGitHub()
    fake.answer("GET", f"/repos/{SLUG}/pulls/8/files?per_page=100", {"message": "boom"}, status=502)
    fake.answer(
        "GET",
        f"/repos/{SLUG}/pulls/9/files?per_page=100",
        {"message": "API rate limit exceeded"},
        status=403,
        headers={"x-ratelimit-remaining": "0"},
    )

    with fake.serving():
        assert _host().get_pr_diff(repo=SLUG, pr_iid=7) == []
        with pytest.raises(CommandFailedError, match="HTTP 502"):
            _host().get_pr_diff(repo=SLUG, pr_iid=8)
        with pytest.raises(CommandFailedError) as limited:
            _host().get_pr_diff(repo=SLUG, pr_iid=9)
        with pytest.raises(IssueNotFoundError):
            _host().get_issue(ISSUE_URL)

    assert "HTTP 403" in limited.value.stderr
    assert "remaining=0" in limited.value.stderr
    assert "API rate limit exceeded" in limited.value.stderr


_WRITES: list[Callable[[GitHubCodeHost], object]] = [
    lambda host: host.create_issue(repo=SLUG, title="t", body="b", labels=["bug"]),
    lambda host: host.post_issue_comment(issue_url=ISSUE_URL, body="b"),
    lambda host: host.update_issue_comment(issue_url=ISSUE_URL, comment_id=3, body="b"),
    lambda host: host.delete_issue_comment(issue_url=ISSUE_URL, comment_id=3),
    lambda host: host.close_issue(issue_url=ISSUE_URL, reason=IssueCloseReason.COMPLETED),
    lambda host: host.update_issue(issue_url=ISSUE_URL, body="b"),
    lambda host: host.edit_issue_labels(issue_url=ISSUE_URL, add=("bug",), remove=()),
    lambda host: host.post_pr_comment(repo=SLUG, pr_iid=7, body="b"),
    lambda host: host.update_pr_body(pr_url=PR_URL, body="b"),
    lambda host: host.submit_pr_review(
        repo=SLUG, pr_iid=7, review=PrReview(commit_sha=HEAD, body="b", comments=(), marker="")
    ),
    lambda host: host.resolve_review_thread(repo=SLUG, pr_iid=7, thread_id="T1"),
]


@pytest.mark.parametrize("write", _WRITES)
def test_every_write_is_withheld_before_any_request_when_no_guard_is_registered(
    write: Callable[[GitHubCodeHost], object],
) -> None:
    fake = FakeGitHub()

    with (
        fake.serving(),
        patch("teatree.core.overlay_loader.get_all_overlays", return_value={}),
        pytest.raises(OutboundBlockedError, match="no forge-write guard is registered"),
    ):
        write(_host())

    assert fake.requests == []


@pytest.mark.parametrize(
    "document",
    [
        "# a read\nmutation { mergePullRequest(input: {}) { clientMutationId } }",
        "query { viewer { login } } mutation { mergePullRequest(input: {}) { clientMutationId } }",
        "query { viewer { login ~ } }",
    ],
)
def test_the_read_path_refuses_any_document_it_cannot_prove_is_only_a_query(document: str) -> None:
    fake = FakeGitHub()

    with fake.serving(), pytest.raises(OutboundBlockedError):
        api_graphql(document, {}, token=TOKEN)

    assert fake.requests == []


def test_the_merge_is_refused_without_a_request() -> None:
    fake = FakeGitHub()
    message = PrMessage(title="t", body="b")

    with fake.serving():
        result = _host().merge_pr_squash_bound(slug=SLUG, pr_id=7, expected_head_oid=HEAD, message=message)

    assert (result.returncode, fake.requests) == (4, [])
    assert MERGE_REFUSED in result.stderr


_MERGE_READS: list[tuple[str, object, object]] = [
    ("fetch_live_head_sha", HEAD, HEAD_SHA_UNREADABLE),
    ("fetch_pr_author", "pr-author", ""),
    ("fetch_pr_draft_state", DraftState.NOT_DRAFT, DraftState.UNKNOWN),
    ("fetch_pr_same_repo", True, None),
    (
        "fetch_pr_ownership_facts",
        {"user": OPEN_PULL["user"], "labels": OPEN_PULL["labels"], "source_branch": OPEN_PULL["head"]["ref"]},
        {},
    ),
    ("fetch_pr_message", PrMessage(title=OPEN_PULL["title"], body=OPEN_PULL["body"], url=PR_URL), None),
    (
        "fetch_pr_merge_state",
        PrMergeState(state="OPEN", merge_commit_oid="", conflict=MergeConflictState.CLEAN),
        PrMergeState(state="", merge_commit_oid=""),
    ),
]


@pytest.mark.parametrize(("method", "read", "unread"), _MERGE_READS, ids=[row[0] for row in _MERGE_READS])
def test_a_merge_read_answers_from_the_pull_request_and_fails_closed_when_unread(
    method: str, read: object, unread: object
) -> None:
    fake = FakeGitHub()
    fake.answer("GET", PULL, OPEN_PULL)

    with fake.serving():
        assert getattr(_host(), method)(slug=SLUG, pr_id=7) == read
        assert getattr(_host(), method)(slug=SLUG, pr_id=8) == unread


@pytest.mark.parametrize(
    ("fields", "state", "conflict", "merged_sha"),
    [
        ({"mergeable": False}, "OPEN", MergeConflictState.CONFLICTED, ""),
        ({"mergeable": None}, "OPEN", MergeConflictState.UNKNOWN, ""),
        (
            {"state": "closed", "merged": True, "merge_commit_sha": MERGED, "merged_by": {"login": "m"}},
            "MERGED",
            MergeConflictState.CLEAN,
            MERGED,
        ),
        ({"state": "closed"}, "CLOSED", MergeConflictState.CLEAN, ""),
    ],
)
def test_the_merge_state_reads_rest_mergeable_and_the_merge_commit(
    fields: dict[str, object], state: str, conflict: MergeConflictState, merged_sha: str
) -> None:
    fake = FakeGitHub()
    fake.answer("GET", PULL, OPEN_PULL | fields)

    with fake.serving():
        merge_state = _host().fetch_pr_merge_state(slug=SLUG, pr_id=7)

    assert (merge_state.state, merge_state.conflict, merge_state.merge_commit_oid) == (state, conflict, merged_sha)
    assert merge_state.has_merge_commit(MERGED) is bool(merged_sha)


def test_changed_paths_list_a_rename_twice_and_fail_closed() -> None:
    fake = FakeGitHub()
    files = [{"filename": "new.py", "previous_filename": "old.py"}, {"filename": "other.py"}]
    fake.answer("GET", f"{PULL}/files?per_page=100", files)

    with fake.serving():
        assert _host().fetch_pr_changed_paths(slug=SLUG, pr_id=7) == ["new.py", "old.py", "other.py"]
        assert _host().fetch_pr_changed_paths(slug=SLUG, pr_id=8) == [CHANGED_PATHS_UNAVAILABLE]


def _rollup(nodes: list[dict[str, object]] | None, *, more: bool = False) -> dict[str, object]:
    rollup = None if nodes is None else {"contexts": {"pageInfo": {"hasNextPage": more}, "nodes": nodes}}
    pull = {
        "baseRefName": "main",
        "headRefOid": "a" * 40,
        "commits": {"nodes": [{"commit": {"statusCheckRollup": rollup}}]},
    }
    return {"data": {"repository": {"pullRequest": pull}}}


_CHECK_RUN = {
    "__typename": "CheckRun",
    "name": "test",
    "status": "COMPLETED",
    "conclusion": "FAILURE",
    "detailsUrl": "https://github.com/acme/widget/actions/runs/1",
    "startedAt": "2026-08-01T09:00:00Z",
    "completedAt": "2026-08-01T09:05:00Z",
    "checkSuite": {"workflowRun": {"workflow": {"name": "ci"}}},
}
_STATUS = {"__typename": "StatusContext", "context": "lint", "state": "SUCCESS", "targetUrl": "", "createdAt": "x"}
_TEST_ENTRY = {
    key: _CHECK_RUN[key]
    for key in ("__typename", "name", "status", "conclusion", "detailsUrl", "startedAt", "completedAt")
} | {"workflowName": "ci", "suiteCreatedAt": None}
_RULES = f"GET /repos/{SLUG}/rules/branches/main"
_PROTECTION = f"GET /repos/{SLUG}/branches/main/protection/required_status_checks"
_RUNS = f"GET /repos/{SLUG}/actions/runs?head_sha={'a' * 40}&per_page=100"
_PLAN = {"message": "Upgrade to GitHub Pro or make this repository public to enable this feature."}


def _required(*contexts: str) -> list[dict[str, object]]:
    checks = [{"context": name} for name in contexts]
    return [{"type": "required_status_checks", "parameters": {"required_status_checks": checks}}]


@pytest.mark.parametrize(
    ("graphql", "rest", "rollup"),
    [
        (
            _rollup([_CHECK_RUN, _STATUS]),
            {_RULES: (200, _required("test", "deploy"))},
            [_TEST_ENTRY, {"__typename": "StatusContext", "context": "deploy", "state": "EXPECTED"}],
        ),
        (
            _rollup([_CHECK_RUN, _STATUS]),
            {_RULES: (200, []), _PROTECTION: (200, {"contexts": ["lint"]})},
            [{"__typename": "StatusContext", "context": "lint", "state": "SUCCESS", "targetUrl": "", "startedAt": "x"}],
        ),
        (_rollup([_CHECK_RUN]), {_RULES: (200, [])}, [_TEST_ENTRY]),
        (_rollup([]), {_RULES: (200, [])}, [ROLLUP_QUERY_FAILED]),
        (
            _rollup([_CHECK_RUN]),
            {_RULES: (500, {}), _PROTECTION: (403, {"message": "Forbidden"})},
            [ROLLUP_QUERY_FAILED],
        ),
        (
            _rollup(None),
            {
                _RULES: (403, _PLAN),
                _PROTECTION: (403, _PLAN),
                _RUNS: (
                    200,
                    {
                        "total_count": 1,
                        "workflow_runs": [
                            {"name": "CI", "status": "completed", "conclusion": "success", "run_started_at": "t"}
                        ],
                    },
                ),
            },
            [
                {
                    "__typename": "CheckRun",
                    "name": "CI",
                    "status": "COMPLETED",
                    "conclusion": "SUCCESS",
                    "startedAt": "t",
                    "suiteCreatedAt": None,
                }
            ],
        ),
        (
            _rollup(None),
            {_RULES: (403, _PLAN), _PROTECTION: (403, _PLAN), _RUNS: (200, {"total_count": 0, "workflow_runs": []})},
            [ROLLUP_QUERY_FAILED],
        ),
        (_rollup([_CHECK_RUN], more=True), {_RULES: (200, _required("test"))}, [ROLLUP_QUERY_FAILED]),
        ({"errors": [{"message": "Could not resolve"}], "data": {"repository": None}}, {}, [ROLLUP_QUERY_FAILED]),
    ],
    ids=[
        "rules-require-one-reported-one-not",
        "protection-adds-a-context",
        "no-required-check-judges-every-check",
        "no-required-check-and-nothing-reported",
        "neither-source-readable",
        "plan-restricted-reads-actions-runs",
        "plan-restricted-with-no-run-yet",
        "past-one-page",
        "graphql-error",
    ],
)
def test_the_checks_rollup_is_scoped_to_the_required_contexts_and_never_reads_short(
    graphql: object, rest: dict[str, tuple[int, object]], rollup: object
) -> None:
    fake = FakeGitHub(graphql=lambda _query, _variables: graphql)
    for target, (status, payload) in rest.items():
        method, _, path = target.partition(" ")
        fake.answer(method, path, payload, status=status)

    with fake.serving():
        assert _host().fetch_required_checks_rollup(slug=SLUG, pr_id=7) == rollup


@pytest.mark.parametrize("restricted", [_RULES, _PROTECTION])
def test_one_answer_of_the_plan_restriction_holds_for_the_whole_repository(restricted: str) -> None:
    fake = FakeGitHub(graphql=lambda _query, _variables: _rollup(None))
    for target in (_RULES, _PROTECTION):
        payload = _PLAN if target == restricted else {"message": "Resource not accessible by personal access token"}
        fake.answer("GET", target.removeprefix("GET "), payload, status=403)
    run = {"name": "CI", "status": "completed", "conclusion": "success", "run_started_at": "t"}
    fake.answer("GET", _RUNS.removeprefix("GET "), {"total_count": 1, "workflow_runs": [run]})

    with fake.serving():
        (check,) = _host().fetch_required_checks_rollup(slug=SLUG, pr_id=7)

    assert (check["name"], check["conclusion"]) == ("CI", "SUCCESS")


def _threads(nodes: list[dict[str, object]], *, cursor: str | None) -> dict[str, object]:
    page_info = {"hasNextPage": cursor is not None, "endCursor": cursor}
    return {"data": {"repository": {"pullRequest": {"reviewThreads": {"pageInfo": page_info, "nodes": nodes}}}}}


@pytest.mark.parametrize("entry", [{}, {"status": "COMPLETED"}, {"state": "undocumented"}, None])
def test_partial_rollup_alongside_a_passed_check_is_unreadable(entry: object) -> None:
    passed = {**_CHECK_RUN, "conclusion": "SUCCESS"}
    contexts = {"pageInfo": {"hasNextPage": False}, "nodes": [passed, entry]}
    pull = {"commits": {"nodes": [{"commit": {"statusCheckRollup": {"contexts": contexts}}}]}}
    assert rollup_state(rollup_of(pull)) == ""


def _thread(thread_id: str, *, resolved: bool) -> dict[str, object]:
    return {
        "id": thread_id,
        "isResolved": resolved,
        "comments": {"nodes": [{"body": "fix", "path": "a.py", "line": 1}]},
    }


def _approval_graphql(query: str, variables: dict[str, object]) -> object:
    if "reviewThreads" in query:
        if variables.get("after") is None:
            return _threads([_thread("T1", resolved=False)], cursor="c1")
        return _threads([_thread("T2", resolved=True)], cursor=None)
    reviews = [{"author": {"login": "ann"}, "state": "APPROVED"}, {"author": {"login": "bob"}, "state": "APPROVED"}]
    pull = {
        "reviewDecision": "APPROVED",
        "baseRefName": "main",
        "reviews": {"pageInfo": {"hasNextPage": False}, "nodes": reviews},
    }
    return {"data": {"repository": {"pullRequest": pull}}}


def test_the_approval_snapshot_reads_the_decision_reviews_rules_and_every_thread_page() -> None:
    fake = FakeGitHub(graphql=_approval_graphql)
    rule = {"type": "pull_request", "parameters": {"required_approving_review_count": 2}}
    fake.answer("GET", f"/repos/{SLUG}/rules/branches/main", [rule])
    fake.answer("GET", f"/repos/{SLUG}/pulls/7/reviews?per_page=100", [])

    with fake.serving():
        state = _host().get_mr_approvals(repo=SLUG, pr_iid=7)
        threads = _host().list_review_threads(repo=SLUG, pr_iid=7)

    assert state == {
        "approvals_left": 0,
        "approved_by": [],
        "unresolved_resolvable": 1,
        "count": 2,
        "required": 2,
        "changes_requested": False,
    }
    assert [thread["id"] for thread in threads] == ["T1", "T2"]


def test_an_unreadable_thread_walk_fails_the_approval_closed() -> None:
    fake = FakeGitHub(graphql=lambda query, _v: _threads([], cursor="") if "reviewThreads" in query else {})

    with fake.serving():
        state = _host().get_mr_approvals(repo=SLUG, pr_iid=7)
        with pytest.raises(RuntimeError, match="Cannot read the review threads"):
            _host().list_review_threads(repo=SLUG, pr_iid=7)

    assert (state["approvals_left"], state["unresolved_resolvable"]) == (1, 1)


def test_the_open_pr_of_a_branch_is_its_url_none_found_is_empty_and_unread_is_unknown(tmp_path: Path) -> None:
    subprocess.run([_GIT, "init", "-q", "-b", "main", str(tmp_path)], check=True)
    subprocess.run([_GIT, "-C", str(tmp_path), "remote", "add", "origin", f"https://github.com/{SLUG}.git"], check=True)
    fake = FakeGitHub()
    fake.answer("GET", f"/repos/{SLUG}/pulls?state=open&head=acme:fix%2Fexport", [{"html_url": PR_URL}])
    fake.answer("GET", f"/repos/{SLUG}/pulls?state=open&head=acme:idle", [])
    fake.answer("GET", f"/repos/{SLUG}/pulls?state=open&head=acme:broken", {"message": "boom"}, status=500)

    with fake.serving():
        found = [
            _host().fetch_open_pr_url_for_branch(repo=str(tmp_path), branch=branch)
            for branch in ("fix/export", "idle", "broken")
        ]

    assert found == [PR_URL, "", None]


def test_a_reviewer_who_submitted_a_review_is_still_named_and_an_unread_review_list_is_unknown() -> None:
    fake = FakeGitHub()
    fake.answer("GET", PULL, OPEN_PULL | {"requested_reviewers": [{"login": "asked"}], "assignees": []})
    fake.answer("GET", f"{PULL}/reviews?per_page=100", [{"user": {"login": BOT}, "state": "COMMENTED"}])

    with fake.serving():
        named = _host().get_pr_review_request_logins(pr_url=PR_URL)
        fake.answer("GET", f"{PULL}/reviews?per_page=100", {"message": "boom"}, status=502)
        unread = _host().get_pr_review_request_logins(pr_url=PR_URL)

    assert (named, unread) == (("asked", BOT), None)


def test_only_a_review_written_by_hand_names_its_author_as_asked() -> None:
    fake = FakeGitHub()
    fake.answer("GET", PULL, OPEN_PULL | {"requested_reviewers": [], "assignees": []})
    fake.answer(
        "GET",
        f"{PULL}/reviews?per_page=100",
        [
            {"user": {"login": "owner"}, "state": "COMMENTED", "body": f"{REVIEW_MARKER_PREFIX} {HEAD} -->\nFindings"},
            {"user": {"login": "owner"}, "state": "APPROVED", "body": ""},
            {"user": {"login": "draft-reviewer"}, "state": "PENDING", "body": "Still drafting"},
            {"user": {"login": "owner"}, "state": "DISMISSED", "body": ""},
            {"user": {"login": "lint-tool"}, "state": "COMMENTED", "body": "<!-- lint-report: 3 -->\nThree warnings"},
            {"user": {"login": "colleague"}, "state": "CHANGES_REQUESTED", "body": "Please rename this."},
        ],
    )

    with fake.serving():
        every_review = _host().get_pr_review_request_logins(pr_url=PR_URL)
        by_hand = _host().get_pr_review_request_logins(pr_url=PR_URL, by_hand=True)

    assert every_review == ("owner", "lint-tool", "colleague")
    assert by_hand == ("colleague",)


@pytest.mark.django_db
class TestGitHubReviewAdmission:
    @pytest.mark.parametrize("mode", ["company", "personal"])
    @pytest.mark.parametrize(
        "review",
        [
            {"user": {"login": "owner"}, "body": "Findings"},
            {"state": "COMMENTED", "body": "Findings"},
            {"user": {"login": "owner"}, "state": "COMMENTED"},
            {"user": {"login": "owner"}, "state": "COMMENTED", "body": ["Findings"]},
        ],
        ids=["state-missing", "reviewer-missing", "body-missing", "body-malformed"],
    )
    def test_an_incomplete_github_review_defers_admission(
        self, monkeypatch: pytest.MonkeyPatch, mode: str, review: RawAPIDict
    ) -> None:
        class GitHubAdmissionForge(Forge):
            def get_pr_review_request_logins(self, *, pr_url: str, by_hand: bool = False) -> tuple[str, ...] | None:
                return _host().get_pr_review_request_logins(pr_url=pr_url, by_hand=by_hand)

        monkeypatch.setenv(MODE_SETTING, mode)
        register_owner_aliases("owner")
        ticket = Ticket.objects.create(overlay="t3-teatree", issue_url=PR_URL, role=Ticket.Role.REVIEWER)
        fake = FakeGitHub()
        fake.answer("GET", PULL, OPEN_PULL | {"requested_reviewers": [{"login": "owner"}], "assignees": []})
        fake.answer("GET", f"{PULL}/reviews?per_page=100", [review])

        with (
            fake.serving(),
            freeze_time("2026-11-07 12:00:00+00:00"),
            patch("teatree.core.review.pr_open_state.get_backend_provider", return_value=GitHubAdmissionForge()),
            patch("teatree.core.review.pr_open_state.get_overlay_for_ticket", return_value=object()),
        ):
            assert schedule_external_review(ticket) is ReviewDeclined.PR_STATE_UNKNOWN

        ticket.refresh_from_db()
        assert ticket.extra[SKIP_REASON_KEY] == UNREADABLE_REASON
        assert not ticket.tasks.exists()


def test_targeted_pr_search_requires_read_before_sending(monkeypatch: pytest.MonkeyPatch) -> None:
    declare(monkeypatch, [entry("example", SLUG, forge="github", actions=["review"])])
    fake = FakeGitHub()
    fake.answer("GET", _search(f"repo:{SLUG} is:pr"), {"total_count": 1, "items": [OPEN_PULL]})
    with fake.serving(), pytest.raises(CommandFailedError, match="with the read action"):
        _host().list_prs(repo=SLUG)
    assert fake.requests == []


def test_global_search_returns_only_readable_repositories(monkeypatch: pytest.MonkeyPatch) -> None:
    declare(monkeypatch, [entry("example", SLUG, forge="github", actions=[])])
    fake = FakeGitHub()
    other = {"number": 8, "repository_url": "https://api.github.com/repos/another/project"}
    fake.answer(
        "GET",
        _search("is:pr is:open author:factory-bot"),
        {"total_count": 3, "items": [OPEN_PULL, other, {"number": 9}]},
    )

    with fake.serving():
        assert _host().list_my_prs(author=BOT, enrich=False) == [other]
