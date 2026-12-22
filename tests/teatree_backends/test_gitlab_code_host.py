import logging
from collections.abc import Callable
from unittest.mock import MagicMock, patch

import httpx
import pytest

from teatree.backends.gitlab import GitLabCodeHost
from teatree.backends.gitlab import subissues as _subissues
from teatree.backends.gitlab.api import GitLabAPI, ProjectInfo
from teatree.backends.gitlab.discussions import (
    _count_unresolved_resolvable_threads,
    _note_author,
    thread_opened_solely_by,
)
from teatree.core.backend_protocols import (
    ApprovalState,
    BackendResolutionError,
    DraftState,
    IssueCloseReason,
    IssueResolutionSpec,
    PartialReviewPublishError,
    PrReview,
    PrReviewComment,
    PullRequestSpec,
    approval_granted,
)
from teatree.core.self_forge_identities import NOT_SELF_AUTHORED_REASON, ExternalIssueRefusedError
from teatree.utils.throttled_log import reset_throttle


def _project() -> ProjectInfo:
    return ProjectInfo(project_id=42, path_with_namespace="org/repo", short_name="repo", default_branch="main")


def _client_for_create() -> MagicMock:
    client = MagicMock(spec=GitLabAPI)
    project = _project()
    client.resolve_project.return_value = client.resolve_project_from_remote.return_value = project
    client.get_json.return_value = {"id": project.project_id, "path_with_namespace": project.path_with_namespace}
    return client


def _two_page_http_side_effect(page1: list[dict], page2: list[dict]):
    """httpx.Client.get side-effect: page 1 advertises x-next-page=2, page 2 ends it.

    ``get_json_paginated`` appends ``&page=N``; this routes the request by that
    marker so a real ``GitLabAPI`` walks both pages.
    """

    def _side_effect(url: str, **_: object) -> MagicMock:
        resp = MagicMock()
        resp.raise_for_status.return_value = None
        if "page=2" in url:
            resp.json.return_value = page2
            resp.headers = {"x-next-page": ""}
        else:
            resp.json.return_value = page1
            resp.headers = {"x-next-page": "2"}
        return resp

    return _side_effect


def test_create_pr_uses_repo_remote_and_auto_labels(tmp_path) -> None:
    client = _client_for_create()
    client.post_json.return_value = {"iid": 7}
    host = GitLabCodeHost(client=client)
    repo_path = tmp_path / "repo"
    repo_path.mkdir()

    result = host.create_pr(
        PullRequestSpec(
            repo=str(repo_path),
            branch="feature-branch",
            title="feat: add labels",
            description="body",
            labels=["Workflow::Gamma check", "customer::foo"],
        ),
    )

    assert result == {"iid": 7}
    client.resolve_project_from_remote.assert_called_once_with(str(repo_path))
    client.post_json.assert_called_once_with(
        "projects/42/merge_requests",
        {
            "source_branch": "feature-branch",
            "target_branch": "main",
            "title": "feat: add labels",
            "description": "body",
            "labels": "Workflow::Gamma check,customer::foo",
        },
    )


def test_create_pr_uses_explicit_target_branch() -> None:
    client = _client_for_create()
    client.post_json.return_value = {"iid": 8}
    host = GitLabCodeHost(client=client)

    host.create_pr(
        PullRequestSpec(
            repo="org/repo",
            branch="feature-branch",
            title="feat: add labels",
            description="body",
            target_branch="develop",
        ),
    )

    client.resolve_project.assert_called_once_with("org/repo")
    client.post_json.assert_called_once_with(
        "projects/42/merge_requests",
        {
            "source_branch": "feature-branch",
            "target_branch": "develop",
            "title": "feat: add labels",
            "description": "body",
        },
    )


def test_create_pr_returns_error_when_project_not_resolved() -> None:
    """create_pr returns error dict when _resolve_project returns None."""
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = None
    host = GitLabCodeHost(client=client)

    result = host.create_pr(
        PullRequestSpec(
            repo="org/unknown",
            branch="feat",
            title="test",
            description="desc",
        ),
    )

    assert result == {"error": "Could not resolve project: org/unknown"}
    client.post_json.assert_not_called()


def test_create_issue_posts_to_project_with_labels() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = _project()
    client.post_json.return_value = {"iid": 3, "web_url": "https://gitlab.com/org/repo/-/issues/3"}
    host = GitLabCodeHost(client=client)

    result = host.create_issue(repo="org/repo", title="t", body="b", labels=["enforcement-gap"])

    assert result == {"iid": 3, "web_url": "https://gitlab.com/org/repo/-/issues/3"}
    client.post_json.assert_called_once_with(
        "projects/42/issues",
        {"title": "t", "description": "b", "labels": "enforcement-gap"},
    )


def test_create_nit_issue_asks_gitlab_to_resolve_discussions() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = _project()
    client.post_json.return_value = {"iid": 3, "web_url": "https://gitlab.com/org/repo/-/issues/3"}
    host = GitLabCodeHost(client=client)

    host.create_issue_resolving_threads(
        IssueResolutionSpec(
            repo="org/repo",
            title="NIT follow-up",
            body="Review the inline points.",
            labels=("nit", "backend"),
            merge_request_iid=42,
            thread_id="discussion-7",
        )
    )

    client.post_json.assert_called_once_with(
        "projects/42/issues",
        {
            "title": "NIT follow-up",
            "description": "Review the inline points.",
            "labels": "nit,backend",
            "merge_request_to_resolve_discussions_of": 42,
            "discussion_to_resolve": "discussion-7",
        },
    )


def test_create_issue_returns_error_when_project_not_resolved() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = None
    host = GitLabCodeHost(client=client)

    assert host.create_issue(repo="org/unknown", title="t", body="b") == {
        "error": "Could not resolve project: org/unknown"
    }
    client.post_json.assert_not_called()


def test_close_issue_puts_state_event_close() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = _project()
    client.put_json.return_value = {"state": "closed"}
    host = GitLabCodeHost(client=client)

    result = host.close_issue(issue_url="https://gitlab.com/org/repo/-/issues/3", reason=IssueCloseReason.COMPLETED)

    assert result == {"state": "closed"}
    client.put_json.assert_called_once_with("projects/42/issues/3", {"state_event": "close"})


def test_close_issue_posts_audit_note_first() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = _project()
    client.put_json.return_value = {"state": "closed"}
    host = GitLabCodeHost(client=client)

    host.close_issue(
        issue_url="https://gitlab.com/org/repo/-/issues/3", reason=IssueCloseReason.NOT_PLANNED, comment="dead"
    )

    client.post_json.assert_called_once_with("projects/42/issues/3/notes", {"body": "dead"})


def test_close_issue_returns_error_when_project_not_resolved() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = None
    host = GitLabCodeHost(client=client)

    assert "error" in host.close_issue(
        issue_url="https://gitlab.com/org/unknown/-/issues/3", reason=IssueCloseReason.NOT_PLANNED
    )
    client.put_json.assert_not_called()


def test_update_issue_puts_the_description() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = _project()
    client.put_json.return_value = {"iid": 3}
    host = GitLabCodeHost(client=client)

    result = host.update_issue(issue_url="https://gitlab.com/org/repo/-/issues/3", body="new umbrella body")

    assert result == {"iid": 3}
    client.put_json.assert_called_once_with("projects/42/issues/3", {"description": "new umbrella body"})


def test_update_pr_title_and_body_put_the_merge_request_fields() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = _project()
    client.put_json.return_value = {"iid": 12}
    host = GitLabCodeHost(client=client)
    url = "https://gitlab.com/org/sub/repo/-/merge_requests/12"

    assert host.update_pr_title(pr_url=url, title="feat(x): a title") == {"iid": 12}
    assert host.update_pr_body(pr_url=url, body="the body") == {"iid": 12}

    client.resolve_project.assert_called_with("org/sub/repo")
    assert [call.args for call in client.put_json.call_args_list] == [
        ("projects/42/merge_requests/12", {"title": "feat(x): a title"}),
        ("projects/42/merge_requests/12", {"description": "the body"}),
    ]


def test_update_pr_text_returns_error_when_project_not_resolved() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = None
    host = GitLabCodeHost(client=client)

    assert "error" in host.update_pr_body(pr_url="https://gitlab.com/org/unknown/-/merge_requests/3", body="x")
    client.put_json.assert_not_called()


def test_update_pr_text_rejects_an_issue_url() -> None:
    client = MagicMock(spec=GitLabAPI)
    host = GitLabCodeHost(client=client)

    assert "error" in host.update_pr_title(pr_url="https://gitlab.com/org/repo/-/issues/3", title="x")
    client.put_json.assert_not_called()


def test_edit_issue_labels_sends_only_the_additive_and_subtractive_fields_it_names() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = _project()
    client.put_json.return_value = {"iid": 3, "labels": ["nit", "backend"]}
    host = GitLabCodeHost(client=client)
    url = "https://gitlab.com/org/repo/-/issues/3"

    result = host.edit_issue_labels(issue_url=url, add=("nit", "backend"), remove=())
    host.edit_issue_labels(issue_url=url, add=(), remove=("nit",))

    assert result["labels"] == ["nit", "backend"]
    assert [call.args for call in client.put_json.call_args_list] == [
        ("projects/42/issues/3", {"add_labels": "nit,backend"}),
        ("projects/42/issues/3", {"remove_labels": "nit"}),
    ]


def test_a_work_item_url_is_read_and_written_as_the_same_issue() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = _project()
    client.get_issue.return_value = {"iid": 249, "description": "umbrella"}
    client.put_json.return_value = {"iid": 249}
    host = GitLabCodeHost(client=client)
    url = "https://gitlab.com/org/sub/repo/-/work_items/249"

    assert host.get_issue(url) == {"iid": 249, "description": "umbrella"}
    assert host.update_issue(issue_url=url, body="folded") == {"iid": 249}

    client.resolve_project.assert_called_with("org/sub/repo")
    client.get_issue.assert_called_once_with(42, 249)
    client.put_json.assert_called_once_with("projects/42/issues/249", {"description": "folded"})


def test_update_issue_returns_error_when_project_not_resolved() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = None
    host = GitLabCodeHost(client=client)

    assert "error" in host.update_issue(issue_url="https://gitlab.com/org/unknown/-/issues/3", body="x")
    client.put_json.assert_not_called()


def test_update_issue_rejects_non_issue_url() -> None:
    client = MagicMock(spec=GitLabAPI)
    host = GitLabCodeHost(client=client)

    assert "error" in host.update_issue(issue_url="https://example.com/not/an/issue", body="x")
    client.put_json.assert_not_called()


def test_search_open_issues_searches_project() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = _project()
    client.get_json_paginated.return_value = [{"iid": 3}]
    host = GitLabCodeHost(client=client)

    result = host.search_open_issues(repo="org/repo", query="fingerprint:abc")

    assert result == [{"iid": 3}]
    endpoint = client.get_json_paginated.call_args[0][0]
    assert endpoint.startswith("projects/42/issues?state=opened&search=")


def test_search_open_issues_returns_empty_when_project_not_resolved() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = None
    host = GitLabCodeHost(client=client)

    assert host.search_open_issues(repo="org/unknown", query="x") == []


def test_list_my_prs_delegates_to_client_list_all_open_mrs() -> None:
    """list_my_prs returns the forge-wide list of MRs authored by user."""
    client = MagicMock(spec=GitLabAPI)
    client.list_all_open_mrs.return_value = [
        {"iid": 1, "title": "MR 1", "web_url": "https://gitlab.com/org/repo/-/merge_requests/1"},
        {"iid": 2, "title": "MR 2", "web_url": "https://gitlab.com/org/other/-/merge_requests/2"},
    ]
    host = GitLabCodeHost(client=client)

    result = host.list_my_prs(author="casey")

    assert len(result) == 2
    assert result[0]["iid"] == 1
    client.list_all_open_mrs.assert_called_once_with("casey", updated_after=None)


def test_list_my_prs_returns_empty_when_no_mrs() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.list_all_open_mrs.return_value = []
    host = GitLabCodeHost(client=client)

    assert host.list_my_prs(author="casey") == []


def test_list_review_requested_prs_delegates_to_client() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.list_open_mrs_as_reviewer.return_value = [{"iid": 5, "title": "MR 5"}]
    host = GitLabCodeHost(client=client)

    result = host.list_review_requested_prs(reviewer="casey")

    assert result == [{"iid": 5, "title": "MR 5"}]
    client.list_open_mrs_as_reviewer.assert_called_once_with("casey", updated_after=None)


def test_list_assigned_issues_delegates_to_client() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.list_open_issues_for_assignee.return_value = [{"iid": 3, "title": "Issue 3"}]
    host = GitLabCodeHost(client=client)

    result = host.list_assigned_issues(assignee="casey")

    assert result == [{"iid": 3, "title": "Issue 3"}]
    client.list_open_issues_for_assignee.assert_called_once_with("casey", project_slugs=())


def test_list_assigned_issues_passes_repo_scope_to_client() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.list_open_issues_for_assignee.return_value = []
    host = GitLabCodeHost(client=client)

    host.list_assigned_issues(assignee="casey", repo_slugs=("acme/backend",))

    client.list_open_issues_for_assignee.assert_called_once_with(
        "casey",
        project_slugs=("acme/backend",),
    )


def test_list_authored_issues_delegates_to_client() -> None:
    """The author-scoped intake query: issues the trusted human FILED."""
    client = MagicMock(spec=GitLabAPI)
    client.list_open_issues_for_author.return_value = [{"iid": 4, "title": "Issue 4"}]
    host = GitLabCodeHost(client=client)

    result = host.list_authored_issues(author="trusted-colleague")

    assert result == [{"iid": 4, "title": "Issue 4"}]
    client.list_open_issues_for_author.assert_called_once_with("trusted-colleague", project_slugs=())


def test_list_authored_issues_scopes_to_project_slugs() -> None:
    """repo_slugs plumb through to the client as ``project_slugs`` — the cross-repo firehose fix."""
    client = MagicMock(spec=GitLabAPI)
    client.list_open_issues_for_author.return_value = []
    host = GitLabCodeHost(client=client)

    host.list_authored_issues(author="trusted-colleague", repo_slugs=("org/repo", "org/other"))

    client.list_open_issues_for_author.assert_called_once_with(
        "trusted-colleague", project_slugs=("org/repo", "org/other")
    )


def test_post_pr_comment_returns_error_when_project_not_resolved() -> None:
    """post_pr_comment returns error when project cannot be resolved."""
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = None
    host = GitLabCodeHost(client=client)

    result = host.post_pr_comment(repo="org/unknown", pr_iid=10, body="note")

    assert result == {"error": "Could not resolve project: org/unknown"}
    client.post_json.assert_not_called()


def test_post_pr_comment_posts_to_correct_endpoint() -> None:
    """post_pr_comment posts comment body to the MR notes endpoint."""
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = _project()
    client.post_json.return_value = {"id": 99}
    host = GitLabCodeHost(client=client)

    result = host.post_pr_comment(repo="org/repo", pr_iid=10, body="Test note")

    assert result == {"id": 99}
    client.post_json.assert_called_once_with(
        "projects/42/merge_requests/10/notes",
        {"body": "Test note"},
    )


def test_post_pr_comment_returns_empty_dict_when_post_returns_none() -> None:
    """post_pr_comment returns {} when post_json returns None."""
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = _project()
    client.post_json.return_value = None
    host = GitLabCodeHost(client=client)

    result = host.post_pr_comment(repo="org/repo", pr_iid=5, body="note")

    assert result == {}


# ---------------------------------------------------------------------------
# Author-aware stale-bot-thread filtering
# ---------------------------------------------------------------------------


_MISSING = object()


def _note(*, author: object = "bot", resolvable: bool = True, resolved: bool = False) -> dict:
    """A discussion note: ``author`` is the raw value (dict / None / missing)."""
    note: dict = {"resolvable": resolvable, "resolved": resolved}
    if author is not _MISSING:
        note["author"] = {"username": author} if isinstance(author, str) else author
    return note


def _thread(*notes: dict) -> dict:
    return {"notes": list(notes)}


class TestNoteAuthor:
    def test_reads_username_from_author_dict(self) -> None:
        assert _note_author({"author": {"username": "bot"}}) == "bot"

    def test_null_author_is_empty(self) -> None:
        # System notes carry author: null — must not blow up mid-walk.
        assert _note_author({"author": None}) == ""

    def test_absent_author_is_empty(self) -> None:
        assert _note_author({}) == ""

    def test_non_string_username_is_empty(self) -> None:
        assert _note_author({"author": {"username": 123}}) == ""


class TestThreadOpenedSolelyBy:
    def test_true_when_bot_opened_and_only_bot_replied(self) -> None:
        thread = _thread(_note(author="bot"), _note(author="bot"))

        assert thread_opened_solely_by(thread, "bot") is True

    def test_false_when_a_human_replied(self) -> None:
        # ANTI-VACUITY: resolving this would discard a real human objection.
        thread = _thread(_note(author="bot"), _note(author="carol"))

        assert thread_opened_solely_by(thread, "bot") is False

    def test_survives_null_author_note(self) -> None:
        # A system note (author: null) is not "someone else" — still bot-only.
        thread = _thread(_note(author="bot"), _note(author=None))

        assert thread_opened_solely_by(thread, "bot") is True

    def test_false_when_someone_else_opened(self) -> None:
        thread = _thread(_note(author="carol"), _note(author="bot"))

        assert thread_opened_solely_by(thread, "bot") is False

    def test_false_for_blank_author(self) -> None:
        # A missing bot-username config must never eat every thread.
        thread = _thread(_note(author="bot"))

        assert thread_opened_solely_by(thread, "") is False

    def test_false_when_no_notes(self) -> None:
        assert thread_opened_solely_by({"notes": []}, "bot") is False


class TestCountUnresolvedResolvableThreads:
    def test_default_counts_every_unresolved_resolvable_thread(self) -> None:
        discussions = [
            _thread(_note(author="bot", resolved=False)),
            _thread(_note(author="carol", resolved=False)),
            _thread(_note(author="bot", resolved=True)),  # resolved → not counted
        ]

        assert _count_unresolved_resolvable_threads(discussions) == 2

    def test_default_is_byte_identical_when_ignore_author_blank(self) -> None:
        discussions = [_thread(_note(author="bot")), _thread(_note(author="carol"))]

        assert _count_unresolved_resolvable_threads(discussions, ignore_author="") == 2

    def test_ignore_author_excludes_stale_bot_only_thread(self) -> None:
        discussions = [
            _thread(_note(author="bot")),  # stale bot-only → excluded
            _thread(_note(author="carol")),  # human → kept
        ]

        assert _count_unresolved_resolvable_threads(discussions, ignore_author="bot") == 1

    def test_ignore_author_keeps_bot_thread_with_human_reply(self) -> None:
        # ANTI-VACUITY: a human reply makes the bot thread a live objection.
        discussions = [_thread(_note(author="bot"), _note(author="carol"))]

        assert _count_unresolved_resolvable_threads(discussions, ignore_author="bot") == 1


def test_list_pr_discussions_delegates_to_client() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = _project()
    client.get_mr_discussions.return_value = [{"id": "a", "notes": []}]
    host = GitLabCodeHost(client=client)

    result = host.list_pr_discussions(repo="org/repo", pr_iid=10)

    assert result == [{"id": "a", "notes": []}]
    client.get_mr_discussions.assert_called_once_with(42, 10)


def test_list_review_threads_exposes_inline_notes() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = _project()
    client.get_mr_discussions.return_value = [
        {
            "id": "discussion-7",
            "resolved": False,
            "notes": [{"id": 7, "body": "Nit: rename", "position": {"new_path": "x.py", "new_line": 2}}],
        }
    ]
    host = GitLabCodeHost(client=client)

    threads = host.list_review_threads(repo="org/repo", pr_iid=10)

    assert threads[0]["id"] == "discussion-7"
    notes = threads[0]["notes"]
    assert isinstance(notes, list)
    assert isinstance(notes[0], dict)
    assert notes[0]["body"] == "Nit: rename"


def test_resolve_review_thread_uses_gitlab_discussion_api() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = _project()
    client.put_json.return_value = {"id": "discussion-7", "resolved": True}
    host = GitLabCodeHost(client=client)

    resolved = host.resolve_review_thread(repo="org/repo", pr_iid=10, thread_id="discussion-7")

    assert resolved["resolved"] is True
    client.put_json.assert_called_once_with(
        "projects/42/merge_requests/10/discussions/discussion-7", {"resolved": True}
    )


def test_review_thread_read_refuses_unresolved_project() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = None
    host = GitLabCodeHost(client=client)

    with pytest.raises(RuntimeError, match="Cannot read review threads"):
        host.list_review_threads(repo="org/unknown", pr_iid=10)


def test_review_thread_resolution_requires_confirmation() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = _project()
    client.put_json.return_value = {"id": "discussion-7", "resolved": False}
    host = GitLabCodeHost(client=client)

    with pytest.raises(RuntimeError, match="not confirmed"):
        host.resolve_review_thread(repo="org/repo", pr_iid=10, thread_id="discussion-7")


def test_list_pr_discussions_returns_empty_when_project_unresolved() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = None
    host = GitLabCodeHost(client=client)

    assert host.list_pr_discussions(repo="org/unknown", pr_iid=10) == []
    client.get_mr_discussions.assert_not_called()


def test_current_user_proxies_to_api_username() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.current_username.return_value = "souliane"
    host = GitLabCodeHost(client=client)

    assert host.current_user() == "souliane"
    client.current_username.assert_called_once_with()


def test_create_pr_falls_back_to_cwd_remote_for_bare_repo_name(tmp_path, monkeypatch) -> None:
    """A bare repo name (no slash, no existing path) resolves via the CWD's git remote.

    Regression guard for overlay issue t3-acme#1234: ``Worktree.repo_path`` stores
    a bare repo name, so callers passing it directly must still reach the
    GitLab project via the CWD's ``origin`` remote.
    """
    monkeypatch.chdir(tmp_path)
    client = _client_for_create()
    client.post_json.return_value = {"iid": 9}
    host = GitLabCodeHost(client=client)

    host.create_pr(PullRequestSpec(repo="teatree", branch="feat", title="x", description="y"))

    client.resolve_project_from_remote.assert_called_once_with(".")
    client.resolve_project.assert_not_called()


def test_create_pr_uses_explicit_slug_when_repo_has_namespace() -> None:
    """A ``namespace/repo`` slug still hits ``resolve_project`` directly — no CWD fallback."""
    client = _client_for_create()
    client.post_json.return_value = {"iid": 11}
    host = GitLabCodeHost(client=client)

    host.create_pr(PullRequestSpec(repo="org/nested/repo", branch="feat", title="x", description="y"))

    client.resolve_project.assert_called_once_with("org/nested/repo")
    client.resolve_project_from_remote.assert_not_called()


def test_create_sub_issue_refuses_a_colleagues_parent_before_any_forge_write() -> None:
    """The child-link inverse case: nesting under someone else's ticket is a mutation too."""
    client = MagicMock(spec=GitLabAPI)
    host = GitLabCodeHost(client=client)

    with patch(
        "teatree.backends.gitlab.client.require_self_authored_issue",
        side_effect=ExternalIssueRefusedError(
            "https://gitlab.com/org/repo/-/issues/8", "someone.else", NOT_SELF_AUTHORED_REASON
        ),
    ) as guard:
        result = host.create_sub_issue(parent_url="https://gitlab.com/org/repo/-/issues/8", title="child", body="")

    assert "error" in result
    guard.assert_called_once_with(host=host, issue_url="https://gitlab.com/org/repo/-/issues/8")
    client.resolve_project.assert_not_called()
    client.graphql.assert_not_called()


def test_create_sub_issue_proceeds_past_the_guard_for_an_owned_parent() -> None:
    client = MagicMock(spec=GitLabAPI)
    host = GitLabCodeHost(client=client)

    with (
        patch("teatree.backends.gitlab.client.require_self_authored_issue", return_value={}) as guard,
        patch.object(_subissues, "create_child", return_value={"iid": 9, "web_url": "x"}) as create_child,
    ):
        result = host.create_sub_issue(parent_url="https://gitlab.com/org/repo/-/issues/8", title="child", body="")

    guard.assert_called_once_with(host=host, issue_url="https://gitlab.com/org/repo/-/issues/8")
    create_child.assert_called_once()
    assert result == {"iid": 9, "web_url": "x"}


def test_get_issue_parses_url_and_calls_api() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = _project()
    client.get_issue.return_value = {"title": "Bug", "iid": 7}
    host = GitLabCodeHost(client=client)

    result = host.get_issue("https://gitlab.com/org/repo/-/issues/7")

    assert result == {"title": "Bug", "iid": 7}
    client.resolve_project.assert_called_once_with("org/repo")
    client.get_issue.assert_called_once_with(42, 7)


def test_get_issue_rejects_non_issue_url() -> None:
    client = MagicMock(spec=GitLabAPI)
    host = GitLabCodeHost(client=client)

    result = host.get_issue("https://gitlab.com/org/repo/-/merge_requests/12")

    assert "error" in result
    client.resolve_project.assert_not_called()


def test_get_issue_returns_error_when_project_not_resolved() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = None
    host = GitLabCodeHost(client=client)

    result = host.get_issue("https://gitlab.com/missing/repo/-/issues/1")

    assert "error" in result


def test_get_issue_returns_error_when_api_returns_none() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = _project()
    client.get_issue.return_value = None
    host = GitLabCodeHost(client=client)

    result = host.get_issue("https://gitlab.com/org/repo/-/issues/9")

    assert "error" in result


def test_get_review_state_returns_approved_when_user_in_approved_by() -> None:
    from teatree.core.backend_protocols import ReviewState

    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = _project()
    client.get_mr_approvals.return_value = {"approved_by": ["casey", "carol"]}
    host = GitLabCodeHost(client=client)

    result = host.get_review_state(
        pr_url="https://gitlab.com/org/repo/-/merge_requests/12",
        reviewer="casey",
    )

    assert result == ReviewState.APPROVED
    client.resolve_project.assert_called_once_with("org/repo")
    client.get_mr_approvals.assert_called_once_with(42, 12)
    client.get_json.assert_not_called()


def test_get_review_state_returns_pending_when_assigned_but_not_approved() -> None:
    from teatree.core.backend_protocols import ReviewState

    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = _project()
    client.get_mr_approvals.return_value = {"approved_by": []}
    client.get_json.return_value = {"reviewers": [{"username": "casey"}]}
    host = GitLabCodeHost(client=client)

    result = host.get_review_state(
        pr_url="https://gitlab.com/org/repo/-/merge_requests/12",
        reviewer="casey",
    )

    assert result == ReviewState.PENDING
    client.get_json.assert_called_once_with("projects/42/merge_requests/12")


def test_get_review_state_returns_none_when_user_neither_approved_nor_assigned() -> None:
    from teatree.core.backend_protocols import ReviewState

    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = _project()
    client.get_mr_approvals.return_value = {"approved_by": []}
    client.get_json.return_value = {"reviewers": []}
    host = GitLabCodeHost(client=client)

    assert (
        host.get_review_state(
            pr_url="https://gitlab.com/org/repo/-/merge_requests/12",
            reviewer="casey",
        )
        == ReviewState.NONE
    )


def test_get_review_state_returns_none_for_unparseable_url() -> None:
    from teatree.core.backend_protocols import ReviewState

    client = MagicMock(spec=GitLabAPI)
    host = GitLabCodeHost(client=client)

    assert host.get_review_state(pr_url="https://github.com/o/r/pull/7", reviewer="casey") == ReviewState.NONE
    client.resolve_project.assert_not_called()


def test_get_review_state_returns_none_when_project_unresolved() -> None:
    from teatree.core.backend_protocols import ReviewState

    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = None
    host = GitLabCodeHost(client=client)

    assert (
        host.get_review_state(
            pr_url="https://gitlab.com/org/repo/-/merge_requests/12",
            reviewer="casey",
        )
        == ReviewState.NONE
    )


def test_get_review_state_returns_none_when_reviewer_empty() -> None:
    from teatree.core.backend_protocols import ReviewState

    client = MagicMock(spec=GitLabAPI)
    host = GitLabCodeHost(client=client)

    assert (
        host.get_review_state(
            pr_url="https://gitlab.com/org/repo/-/merge_requests/12",
            reviewer="",
        )
        == ReviewState.NONE
    )
    client.resolve_project.assert_not_called()


def test_post_issue_comment_posts_to_issue_notes_endpoint() -> None:
    """post_issue_comment posts the body to the issue notes endpoint."""
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = _project()
    client.post_json.return_value = {"id": 555}
    host = GitLabCodeHost(client=client)

    result = host.post_issue_comment(
        issue_url="https://gitlab.com/org/repo/-/issues/7",
        body="A clarifying question",
    )

    assert result == {"id": 555}
    client.resolve_project.assert_called_once_with("org/repo")
    client.post_json.assert_called_once_with(
        "projects/42/issues/7/notes",
        {"body": "A clarifying question"},
    )


def test_post_issue_comment_supports_work_items_url() -> None:
    """GitLab serves the same iid under /-/work_items/<iid>; it must work too."""
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = _project()
    client.post_json.return_value = {"id": 1}
    host = GitLabCodeHost(client=client)

    result = host.post_issue_comment(
        issue_url="https://gitlab.com/group/sub/repo/-/work_items/469",
        body="note",
    )

    assert result == {"id": 1}
    client.resolve_project.assert_called_once_with("group/sub/repo")
    client.post_json.assert_called_once_with(
        "projects/42/issues/469/notes",
        {"body": "note"},
    )


def test_post_issue_comment_rejects_non_issue_url() -> None:
    client = MagicMock(spec=GitLabAPI)
    host = GitLabCodeHost(client=client)

    result = host.post_issue_comment(
        issue_url="https://gitlab.com/org/repo/-/merge_requests/12",
        body="note",
    )

    assert result == {"error": "Not a GitLab issue URL: https://gitlab.com/org/repo/-/merge_requests/12"}
    client.post_json.assert_not_called()


def test_post_issue_comment_returns_error_when_project_not_resolved() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = None
    host = GitLabCodeHost(client=client)

    result = host.post_issue_comment(
        issue_url="https://gitlab.com/org/repo/-/issues/7",
        body="note",
    )

    assert result == {"error": "Could not resolve project: org/repo"}
    client.post_json.assert_not_called()


def test_post_issue_comment_returns_empty_dict_when_post_returns_none() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = _project()
    client.post_json.return_value = None
    host = GitLabCodeHost(client=client)

    result = host.post_issue_comment(
        issue_url="https://gitlab.com/org/repo/-/issues/7",
        body="note",
    )

    assert result == {}


def test_list_issue_comments_hits_notes_endpoint() -> None:
    """list_issue_comments paginates the issue notes endpoint with per_page=100."""
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = _project()
    client.get_json_paginated.return_value = [{"id": 1, "body": "a"}, {"id": 2, "body": "b"}]
    host = GitLabCodeHost(client=client)

    result = host.list_issue_comments(issue_url="https://gitlab.com/org/repo/-/issues/7")

    assert result == [{"id": 1, "body": "a"}, {"id": 2, "body": "b"}]
    client.get_json_paginated.assert_called_once_with("projects/42/issues/7/notes?per_page=100")


def test_list_issue_comments_supports_work_items_url() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = _project()
    client.get_json_paginated.return_value = []
    host = GitLabCodeHost(client=client)

    result = host.list_issue_comments(issue_url="https://gitlab.com/group/sub/repo/-/work_items/469")

    assert result == []
    client.resolve_project.assert_called_once_with("group/sub/repo")
    client.get_json_paginated.assert_called_once_with("projects/42/issues/469/notes?per_page=100")


def test_list_issue_comments_returns_empty_on_non_issue_url() -> None:
    client = MagicMock(spec=GitLabAPI)
    host = GitLabCodeHost(client=client)

    result = host.list_issue_comments(issue_url="https://gitlab.com/org/repo/-/merge_requests/12")

    assert result == []
    client.get_json_paginated.assert_not_called()


def test_list_issue_comments_returns_empty_when_project_unresolved() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = None
    host = GitLabCodeHost(client=client)

    result = host.list_issue_comments(issue_url="https://gitlab.com/org/repo/-/issues/7")

    assert result == []
    client.get_json_paginated.assert_not_called()


def test_list_issue_comments_returns_paginated_result() -> None:
    """The paginated helper owns the list contract; the method returns it verbatim."""
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = _project()
    client.get_json_paginated.return_value = []
    host = GitLabCodeHost(client=client)

    result = host.list_issue_comments(issue_url="https://gitlab.com/org/repo/-/issues/7")

    assert result == []


def test_update_issue_comment_puts_to_note_endpoint() -> None:
    """update_issue_comment PUTs the new body to the note's endpoint."""
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = _project()
    client.put_json.return_value = {"id": 55, "body": "new"}
    host = GitLabCodeHost(client=client)

    result = host.update_issue_comment(
        issue_url="https://gitlab.com/org/repo/-/issues/7",
        comment_id=55,
        body="new",
    )

    assert result == {"id": 55, "body": "new"}
    client.put_json.assert_called_once_with(
        "projects/42/issues/7/notes/55",
        {"body": "new"},
    )


def test_update_issue_comment_rejects_non_issue_url() -> None:
    client = MagicMock(spec=GitLabAPI)
    host = GitLabCodeHost(client=client)

    result = host.update_issue_comment(
        issue_url="https://gitlab.com/org/repo/-/merge_requests/12",
        comment_id=55,
        body="new",
    )

    assert result == {"error": "Not a GitLab issue URL: https://gitlab.com/org/repo/-/merge_requests/12"}
    client.put_json.assert_not_called()


def test_update_issue_comment_returns_error_when_project_unresolved() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = None
    host = GitLabCodeHost(client=client)

    result = host.update_issue_comment(
        issue_url="https://gitlab.com/org/repo/-/issues/7",
        comment_id=55,
        body="new",
    )

    assert result == {"error": "Could not resolve project: org/repo"}
    client.put_json.assert_not_called()


def test_update_issue_comment_returns_empty_dict_when_put_returns_none() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = _project()
    client.put_json.return_value = None
    host = GitLabCodeHost(client=client)

    result = host.update_issue_comment(
        issue_url="https://gitlab.com/org/repo/-/issues/7",
        comment_id=55,
        body="new",
    )

    assert result == {}


def test_get_pr_open_state_maps_opened_to_open() -> None:
    from teatree.core.backend_protocols import PrOpenState

    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = _project()
    client.get_json.return_value = {"state": "opened"}
    host = GitLabCodeHost(client=client)

    assert host.get_pr_open_state(pr_url="https://gitlab.com/org/repo/-/merge_requests/12") == PrOpenState.OPEN
    client.get_json.assert_called_once_with("projects/42/merge_requests/12")


def test_get_pr_open_state_maps_merged_to_merged() -> None:
    from teatree.core.backend_protocols import PrOpenState

    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = _project()
    client.get_json.return_value = {"state": "merged"}
    host = GitLabCodeHost(client=client)

    assert host.get_pr_open_state(pr_url="https://gitlab.com/org/repo/-/merge_requests/12") == PrOpenState.MERGED


def test_get_pr_open_state_maps_closed_and_locked_to_closed() -> None:
    from teatree.core.backend_protocols import PrOpenState

    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = _project()
    host = GitLabCodeHost(client=client)

    client.get_json.return_value = {"state": "closed"}
    assert host.get_pr_open_state(pr_url="https://gitlab.com/org/repo/-/merge_requests/12") == PrOpenState.CLOSED
    client.get_json.return_value = {"state": "locked"}
    assert host.get_pr_open_state(pr_url="https://gitlab.com/org/repo/-/merge_requests/12") == PrOpenState.CLOSED


def test_get_pr_open_state_unrecognised_state_is_unknown() -> None:
    from teatree.core.backend_protocols import PrOpenState

    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = _project()
    client.get_json.return_value = {"state": "weird"}
    host = GitLabCodeHost(client=client)

    assert host.get_pr_open_state(pr_url="https://gitlab.com/org/repo/-/merge_requests/12") == PrOpenState.UNKNOWN


def test_get_pr_open_state_non_string_or_missing_state_is_unknown() -> None:
    from teatree.core.backend_protocols import PrOpenState

    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = _project()
    host = GitLabCodeHost(client=client)

    client.get_json.return_value = {}  # state key absent
    assert host.get_pr_open_state(pr_url="https://gitlab.com/org/repo/-/merge_requests/12") == PrOpenState.UNKNOWN
    client.get_json.return_value = {"state": 42}  # non-string state
    assert host.get_pr_open_state(pr_url="https://gitlab.com/org/repo/-/merge_requests/12") == PrOpenState.UNKNOWN


def test_get_pr_open_state_unparsable_url_is_unknown() -> None:
    from teatree.core.backend_protocols import PrOpenState

    client = MagicMock(spec=GitLabAPI)
    host = GitLabCodeHost(client=client)

    assert host.get_pr_open_state(pr_url="https://github.com/o/r/pull/7") == PrOpenState.UNKNOWN
    client.resolve_project.assert_not_called()


def test_get_pr_open_state_unresolved_project_is_unknown() -> None:
    from teatree.core.backend_protocols import PrOpenState

    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = None
    host = GitLabCodeHost(client=client)

    assert host.get_pr_open_state(pr_url="https://gitlab.com/org/repo/-/merge_requests/12") == PrOpenState.UNKNOWN


def test_get_pr_open_state_non_dict_payload_is_unknown() -> None:
    from teatree.core.backend_protocols import PrOpenState

    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = _project()
    client.get_json.return_value = ["not", "a", "dict"]
    host = GitLabCodeHost(client=client)

    assert host.get_pr_open_state(pr_url="https://gitlab.com/org/repo/-/merge_requests/12") == PrOpenState.UNKNOWN


def test_get_pr_open_state_any_exception_fails_open_to_unknown() -> None:
    from teatree.core.backend_protocols import PrOpenState

    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.side_effect = RuntimeError("network down / auth error")
    host = GitLabCodeHost(client=client)

    assert host.get_pr_open_state(pr_url="https://gitlab.com/org/repo/-/merge_requests/12") == PrOpenState.UNKNOWN


# ── self-author skip: get_pr_author on GitLabCodeHost ─────────────


def test_get_pr_author_returns_username() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = _project()
    client.get_json.return_value = {"author": {"username": "souliane"}}
    host = GitLabCodeHost(client=client)

    assert host.get_pr_author(pr_url="https://gitlab.com/org/repo/-/merge_requests/12") == "souliane"
    client.get_json.assert_called_once_with("projects/42/merge_requests/12")


def test_get_pr_author_author_less_payload_is_empty() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = _project()
    client.get_json.return_value = {"state": "opened"}
    host = GitLabCodeHost(client=client)

    assert host.get_pr_author(pr_url="https://gitlab.com/org/repo/-/merge_requests/12") == ""


def test_get_pr_author_unparsable_url_is_empty() -> None:
    client = MagicMock(spec=GitLabAPI)
    host = GitLabCodeHost(client=client)

    assert host.get_pr_author(pr_url="https://github.com/o/r/pull/7") == ""
    client.resolve_project.assert_not_called()


def test_get_pr_author_unresolved_project_is_empty() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = None
    host = GitLabCodeHost(client=client)

    assert host.get_pr_author(pr_url="https://gitlab.com/org/repo/-/merge_requests/12") == ""


def test_get_pr_author_non_dict_payload_is_empty() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = _project()
    client.get_json.return_value = ["not", "a", "dict"]
    host = GitLabCodeHost(client=client)

    assert host.get_pr_author(pr_url="https://gitlab.com/org/repo/-/merge_requests/12") == ""


def test_get_pr_author_any_exception_fails_safe_to_empty() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.side_effect = RuntimeError("network down / auth error")
    host = GitLabCodeHost(client=client)

    assert host.get_pr_author(pr_url="https://gitlab.com/org/repo/-/merge_requests/12") == ""


# ── cap B: assign_reviewer on GitLabCodeHost ──────────────────────


def test_assign_reviewer_returns_false_on_blank_inputs() -> None:
    host = GitLabCodeHost(client=MagicMock(spec=GitLabAPI))
    assert host.assign_reviewer(pr_url="", username="alice") is False
    assert host.assign_reviewer(pr_url="https://gitlab.com/o/r/-/merge_requests/1", username="") is False


def test_assign_reviewer_returns_false_on_unparseable_url() -> None:
    host = GitLabCodeHost(client=MagicMock(spec=GitLabAPI))
    assert host.assign_reviewer(pr_url="https://gitlab.com/not-an-mr", username="alice") is False


def test_assign_reviewer_returns_false_when_project_unresolved() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = None
    host = GitLabCodeHost(client=client)

    assert host.assign_reviewer(pr_url="https://gitlab.com/org/repo/-/merge_requests/9", username="alice") is False


def test_assign_reviewer_returns_false_when_user_lookup_fails() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = _project()
    client.resolve_user_id_by_username.return_value = 0
    host = GitLabCodeHost(client=client)

    assert host.assign_reviewer(pr_url="https://gitlab.com/org/repo/-/merge_requests/9", username="ghost") is False


def test_assign_reviewer_delegates_to_client_on_success() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = _project()
    client.resolve_user_id_by_username.return_value = 77
    client.assign_reviewer.return_value = True
    host = GitLabCodeHost(client=client)

    assert host.assign_reviewer(pr_url="https://gitlab.com/org/repo/-/merge_requests/9", username="alice") is True
    client.assign_reviewer.assert_called_once_with(42, 9, 77)


def test_assign_reviewer_swallows_exception_and_returns_false() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.side_effect = RuntimeError("API down")
    host = GitLabCodeHost(client=client)

    assert host.assign_reviewer(pr_url="https://gitlab.com/org/repo/-/merge_requests/9", username="alice") is False


def test_get_mr_approvals_uses_canonical_approvals_left_not_fallback() -> None:
    # On a multi-rule repo the upstream approvals_left is authoritative.
    # required - count (here 1 - 1 = 0) would wrongly say "no approvals left".
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = _project()
    client.get_mr_approvals.return_value = {
        "count": 1,
        "required": 1,
        "approved_by": ["reviewer1"],
        "approvals_left": 2,
    }
    client.get_mr_discussions.return_value = []
    host = GitLabCodeHost(client=client)

    state = host.get_mr_approvals(repo="org/repo", pr_iid=12)

    assert state["approvals_left"] == 2
    assert (state["count"], state["required"]) == (1, 1)


def test_get_mr_approvals_carries_who_may_approve() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = _project()
    client.get_mr_approvals.return_value = {
        "approved_by": [],
        "approvals_left": 1,
        "eligible_approvers": ["group example-group", "jamie.roe"],
    }
    client.get_mr_discussions.return_value = []
    host = GitLabCodeHost(client=client)

    state = host.get_mr_approvals(repo="org/repo", pr_iid=12)

    assert state["eligible_approvers"] == ["group example-group", "jamie.roe"]


@pytest.mark.parametrize(
    ("body", "granted"),
    [
        ({"approved_by": [{"user": {"username": "colleague"}}], "approvals_left": 0, "approvals_required": 1}, True),
        ({"approved_by": [], "approvals_left": 0, "approvals_required": 0}, False),
        ({"approved_by": [{"user": {"username": "colleague"}}], "approvals_left": 1, "approvals_required": 2}, False),
    ],
)
def test_a_gitlab_approvals_body_is_granted_only_with_an_approver_and_nothing_left(
    body: dict[str, object], *, granted: bool
) -> None:
    api = GitLabAPI(token="tok", base_url="https://gitlab.example.com/api/v4")
    with (
        patch.object(api, "resolve_project", return_value=_project()),
        patch.object(api, "get_json", return_value=body),
        patch.object(api, "get_mr_discussions", return_value=[]),
    ):
        state = GitLabCodeHost(client=api).get_mr_approvals(repo="org/repo", pr_iid=12)

    assert approval_granted(state) is granted


def test_list_issue_comments_returns_notes_from_page_two() -> None:
    """A note that sits exclusively on page 2 must be returned, not truncated.

    A non-paginated GET caps at per_page=100, so a ``## Test Plan`` evidence
    note older than the 100 most-recent notes goes unseen and the poster
    duplicates it. Pagination must surface the full note history (>100).
    """
    page1 = [{"id": i, "body": f"c{i}"} for i in range(100)]
    page2 = [{"id": 100, "body": "## Test Plan"}]
    api = GitLabAPI(token="tok", base_url="https://gitlab.example.com/api/v4")
    host = GitLabCodeHost(client=api)
    with (
        patch("httpx.Client.get", side_effect=_two_page_http_side_effect(page1, page2)),
        patch.object(api, "resolve_project", return_value=_project()),
    ):
        result = host.list_issue_comments(issue_url="https://gitlab.com/org/repo/-/issues/7")

    assert len(result) == 101
    assert {"id": 100, "body": "## Test Plan"} in result


def test_search_open_issues_returns_issues_from_page_two() -> None:
    """An open issue past the first page must be found by the dedup search.

    A non-paginated GET caps the matched-issue list at per_page=100; a
    previously-filed enforcement issue on page 2 would be missed and refiled.
    """
    page1 = [{"iid": i} for i in range(100)]
    page2 = [{"iid": 100, "title": "fingerprint:abc"}]
    api = GitLabAPI(token="tok", base_url="https://gitlab.example.com/api/v4")
    host = GitLabCodeHost(client=api)
    with (
        patch("httpx.Client.get", side_effect=_two_page_http_side_effect(page1, page2)),
        patch.object(api, "resolve_project", return_value=_project()),
    ):
        result = host.search_open_issues(repo="org/repo", query="fingerprint:abc")

    assert len(result) == 101
    assert {"iid": 100, "title": "fingerprint:abc"} in result


def test_get_mr_approvals_falls_back_when_left_absent() -> None:
    # When the payload omits approvals_left (sentinel -1), the code-host
    # recomputes required - count.
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = _project()
    client.get_mr_approvals.return_value = {
        "count": 1,
        "required": 3,
        "approved_by": ["reviewer1"],
        "approvals_left": -1,
    }
    client.get_mr_discussions.return_value = []
    host = GitLabCodeHost(client=client)

    state = host.get_mr_approvals(repo="org/repo", pr_iid=12)

    assert state["approvals_left"] == 2


_PARENT_URL = "https://gitlab.com/org/repo/-/work_items/93"
_PARENT_GID = "gid://gitlab/WorkItem/100"
_CHILD_GID = "gid://gitlab/WorkItem/200"
_TASK_TYPE_GID = "gid://gitlab/WorkItems::Type/5"


def _graphql_router(*, child_iid: int, convert_errors=None, link_errors=None):
    """Route create_sub_issue's GraphQL calls by query/mutation content."""

    def _route(query: str, variables: dict | None = None, **_binding: object) -> dict:
        iid = (variables or {}).get("iid")
        if "workItemTypes" in query:
            return {"data": {"workspace": {"workItemTypes": {"nodes": [{"id": _TASK_TYPE_GID, "name": "Task"}]}}}}
        if "workItems(iids" in query:
            gid = _PARENT_GID if iid == "93" else _CHILD_GID
            return {"data": {"project": {"workItems": {"nodes": [{"id": gid}]}}}}
        if "workItemConvert" in query:
            return {"data": {"workItemConvert": {"workItem": {"id": _CHILD_GID}, "errors": convert_errors or []}}}
        return {"data": {"workItemUpdate": {"workItem": {"id": _CHILD_GID}, "errors": link_errors or []}}}

    _ = child_iid
    return _route


def _skip_identity_guard(monkeypatch: "pytest.MonkeyPatch") -> None:
    """These tests cover the create/convert/link mechanics; the guard has its own tests above."""
    monkeypatch.setattr(
        "teatree.backends.gitlab.client.require_self_authored_issue",
        lambda *, host, issue_url: {},
    )


def _host_for_create_sub(
    monkeypatch: "pytest.MonkeyPatch", child_iid: int = 95, **kwargs
) -> tuple[GitLabCodeHost, MagicMock]:
    _skip_identity_guard(monkeypatch)
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = _project()
    client.post_json.return_value = {
        "iid": child_iid,
        "web_url": f"https://gitlab.com/org/repo/-/work_items/{child_iid}",
    }
    client.graphql.side_effect = _graphql_router(child_iid=child_iid, **kwargs)
    return GitLabCodeHost(client=client), client


def test_create_sub_issue_creates_converts_and_links(monkeypatch: "pytest.MonkeyPatch") -> None:
    host, client = _host_for_create_sub(monkeypatch)

    result = host.create_sub_issue(parent_url=_PARENT_URL, title="Finding 1", body="desc", labels=["sec"])

    assert result["iid"] == 95
    assert result["web_url"] == "https://gitlab.com/org/repo/-/work_items/95"
    client.post_json.assert_called_once_with(
        "projects/42/issues",
        {"title": "Finding 1", "description": "desc", "labels": "sec"},
    )
    convert_call = next(c for c in client.graphql.call_args_list if "workItemConvert" in c.args[0])
    assert convert_call.args[1] == {"id": _CHILD_GID, "typeId": _TASK_TYPE_GID}
    link_call = next(c for c in client.graphql.call_args_list if "workItemUpdate" in c.args[0])
    assert link_call.args[1] == {"id": _CHILD_GID, "parentId": _PARENT_GID}
    assert link_call.kwargs["work_item"].project_path == "org/repo"
    assert link_call.kwargs["parent"].global_id == _PARENT_GID


def test_create_sub_issue_rejects_non_gitlab_url(monkeypatch: "pytest.MonkeyPatch") -> None:
    host, _ = _host_for_create_sub(monkeypatch)
    result = host.create_sub_issue(parent_url="https://example.com/foo", title="t", body="")
    assert result == {"error": "Not a GitLab issue URL: https://example.com/foo"}


def test_create_sub_issue_errors_on_unknown_type(monkeypatch: "pytest.MonkeyPatch") -> None:
    host, _ = _host_for_create_sub(monkeypatch)
    result = host.create_sub_issue(parent_url=_PARENT_URL, title="t", body="", child_type="Bogus")
    assert result == {"error": "Unknown work item type: Bogus"}


def test_create_sub_issue_surfaces_convert_errors(monkeypatch: "pytest.MonkeyPatch") -> None:
    host, _ = _host_for_create_sub(monkeypatch, convert_errors=["not allowed"])
    result = host.create_sub_issue(parent_url=_PARENT_URL, title="t", body="")
    assert result == {"error": "Convert to Task failed: not allowed"}


def test_create_sub_issue_surfaces_link_errors(monkeypatch: "pytest.MonkeyPatch") -> None:
    host, _ = _host_for_create_sub(monkeypatch, link_errors=["it's not allowed to add this type of parent item"])
    result = host.create_sub_issue(parent_url=_PARENT_URL, title="t", body="")
    assert result == {"error": "Parent link failed: it's not allowed to add this type of parent item"}


def test_create_sub_issue_errors_when_create_returns_no_iid(monkeypatch: "pytest.MonkeyPatch") -> None:
    host, client = _host_for_create_sub(monkeypatch)
    client.post_json.return_value = {"web_url": "https://gitlab.com/org/repo/-/issues/9"}
    result = host.create_sub_issue(parent_url=_PARENT_URL, title="t", body="")
    assert "no iid" in result["error"]


def test_create_sub_issue_errors_when_project_unresolved(monkeypatch: "pytest.MonkeyPatch") -> None:
    _skip_identity_guard(monkeypatch)
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = None
    host = GitLabCodeHost(client=client)
    result = host.create_sub_issue(parent_url=_PARENT_URL, title="t", body="")
    assert result == {"error": "Could not resolve project: org/repo"}


def test_create_sub_issue_errors_when_parent_gid_unresolved(monkeypatch: "pytest.MonkeyPatch") -> None:
    _skip_identity_guard(monkeypatch)
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = _project()
    client.graphql.return_value = {"data": {"project": {"workItems": {"nodes": []}}}}
    host = GitLabCodeHost(client=client)
    result = host.create_sub_issue(parent_url=_PARENT_URL, title="t", body="")
    assert result == {"error": f"Could not resolve parent work item: {_PARENT_URL}"}


def test_create_sub_issue_propagates_create_issue_error(monkeypatch: "pytest.MonkeyPatch") -> None:
    host, _ = _host_for_create_sub(monkeypatch)
    with patch.object(host, "create_issue", return_value={"error": "Could not resolve project: org/repo"}):
        result = host.create_sub_issue(parent_url=_PARENT_URL, title="t", body="")
    assert result == {"error": "Could not resolve project: org/repo"}


def test_create_sub_issue_errors_when_child_gid_unresolved(monkeypatch: "pytest.MonkeyPatch") -> None:
    _skip_identity_guard(monkeypatch)
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = _project()
    client.post_json.return_value = {"iid": 95, "web_url": "https://gitlab.com/org/repo/-/work_items/95"}

    def _route(query: str, variables: dict | None = None) -> dict:
        if "workItemTypes" in query:
            return {"data": {"workspace": {"workItemTypes": {"nodes": [{"id": _TASK_TYPE_GID, "name": "Task"}]}}}}
        if (variables or {}).get("iid") == "93":
            return {"data": {"project": {"workItems": {"nodes": [{"id": _PARENT_GID}]}}}}
        return {"data": {"project": {"workItems": {"nodes": []}}}}

    client.graphql.side_effect = _route
    host = GitLabCodeHost(client=client)
    result = host.create_sub_issue(parent_url=_PARENT_URL, title="t", body="")
    assert "Could not resolve created child work item" in result["error"]


# --- verify_upload: the upload existence check + relative embed ref ----------

_PNG_MAGIC = b"\x89PNG\r\n\x1a\n" + b"rest"
_WEBM_MAGIC = b"\x1a\x45\xdf\xa3" + b"webm-rest"
_HTML_404 = b"<!DOCTYPE html><html>404</html>"
_UPLOAD = {
    "url": "/uploads/deadbeefcafe/shot.png",
    "full_path": "/-/project/42/uploads/deadbeefcafe/shot.png",
    "markdown": "![shot](/uploads/deadbeefcafe/shot.png)",
}


def _verify_host(*, status: int, content: bytes) -> GitLabCodeHost:
    client = MagicMock(spec=GitLabAPI)
    client.base_url = "https://gitlab.com/api/v4"
    client.resolve_project.return_value = _project()
    client.resolve_project_from_remote.return_value = _project()
    client.fetch_upload.return_value = (status, content)
    return GitLabCodeHost(client=client)


def test_verify_upload_returns_relative_embed_ref_and_ok_on_200_image() -> None:
    host = _verify_host(status=200, content=_PNG_MAGIC)
    result = host.verify_upload(repo="org/repo", upload=_UPLOAD)
    assert result.ok is True
    # The RELATIVE /uploads/<secret>/<file> reference GitLab claims on save —
    # NOT the absolute /-/project/ or any https:// form (which
    # broke the render, because GitLab never claimed the upload).
    assert result.embed_url == "/uploads/deadbeefcafe/shot.png"
    assert result.embed_url.startswith("/uploads/")
    assert "/-/project/" not in result.embed_url
    assert "https://" not in result.embed_url


def test_verify_upload_fails_on_non_200() -> None:
    host = _verify_host(status=404, content=_HTML_404)
    result = host.verify_upload(repo="org/repo", upload=_UPLOAD)
    assert result.ok is False
    assert "404" in result.detail


def test_verify_upload_fails_when_bytes_are_not_the_expected_medium() -> None:
    # 200 but the route served an HTML error page, not the image.
    host = _verify_host(status=200, content=_HTML_404)
    result = host.verify_upload(repo="org/repo", upload=_UPLOAD)
    assert result.ok is False
    assert "not a image" in result.detail


def test_verify_upload_accepts_webm_video_bytes() -> None:
    upload = {
        "url": "/uploads/abc/clip.webm",
        "full_path": "/-/project/42/uploads/abc/clip.webm",
        "markdown": "![clip](/uploads/abc/clip.webm)",
    }
    host = _verify_host(status=200, content=_WEBM_MAGIC)
    result = host.verify_upload(repo="org/repo", upload=upload)
    assert result.ok is True
    assert result.embed_url == "/uploads/abc/clip.webm"


def test_verify_upload_fails_on_unparseable_response() -> None:
    host = _verify_host(status=200, content=_PNG_MAGIC)
    result = host.verify_upload(repo="org/repo", upload={"error": "Could not resolve project: org/repo"})
    assert result.ok is False
    assert "unparsable" in result.detail


def test_verify_upload_fails_on_cross_project_upload() -> None:
    # full_path says project 99 but the repo resolves to project 42 — a
    # relative /uploads upload that silently landed on the wrong project.
    host = _verify_host(status=200, content=_PNG_MAGIC)
    cross = {
        "url": "/uploads/deadbeefcafe/shot.png",
        "full_path": "/-/project/99/uploads/deadbeefcafe/shot.png",
        "markdown": "![shot](/uploads/deadbeefcafe/shot.png)",
    }
    result = host.verify_upload(repo="org/repo", upload=cross)
    assert result.ok is False
    assert "expected 42" in result.detail


def _note_link_client(project: ProjectInfo | None) -> MagicMock:
    client = MagicMock(spec=GitLabAPI)
    client.base_url = "https://gitlab.com/api/v4"
    client.resolve_project.return_value = project
    client.resolve_project_from_remote.return_value = project
    client.fetch_upload.return_value = (200, _PNG_MAGIC)
    return client


def test_verify_upload_reads_a_link_embedded_in_a_note_as_an_upload_of_the_notes_project_alone() -> None:
    link = {"url": "/uploads/deadbeefcafe/shot.png"}
    resolved, unresolved = _note_link_client(_project()), _note_link_client(None)

    found = GitLabCodeHost(client=resolved).verify_upload(repo="org/repo", upload=link)
    unknown = GitLabCodeHost(client=unresolved).verify_upload(repo="org/repo", upload=link)

    assert (found.ok, found.embed_url) == (True, "/uploads/deadbeefcafe/shot.png")
    resolved.fetch_upload.assert_called_once_with(42, "deadbeefcafe", "shot.png")
    assert unknown.ok is False
    unresolved.fetch_upload.assert_not_called()


def test_repo_for_issue_url_returns_the_issues_own_project_slug() -> None:
    host = GitLabCodeHost(client=MagicMock(spec=GitLabAPI))
    # The note's own project — uploads must land here, not a manifest's 2nd repo.
    assert host.repo_for_issue_url("https://gitlab.com/group/sub/client/-/issues/74") == "group/sub/client"
    # Work-item URLs serve the same iid/project.
    assert host.repo_for_issue_url("https://gitlab.com/org/repo/-/work_items/42") == "org/repo"
    # A non-issue URL yields "" (the caller then resolves nothing / fails loud).
    assert host.repo_for_issue_url("https://gitlab.com/org/repo/-/merge_requests/7") == ""


def test_list_prs_builds_state_and_author_filters() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = _project()
    client.get_json_paginated.return_value = [{"iid": 5}]
    host = GitLabCodeHost(client=client)

    result = host.list_prs(repo="org/repo", state="open", author="alice")

    assert result == [{"iid": 5}]
    client.get_json_paginated.assert_called_once_with(
        "projects/42/merge_requests?per_page=100&state=opened&author_username=alice", require_list=True
    )


def test_list_prs_passes_native_state_verbatim() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = _project()
    client.get_json_paginated.return_value = []
    GitLabCodeHost(client=client).list_prs(repo="org/repo", state="merged")

    client.get_json_paginated.assert_called_once_with(
        "projects/42/merge_requests?per_page=100&state=merged", require_list=True
    )


def test_list_prs_omits_empty_filters() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = _project()
    client.get_json_paginated.return_value = []
    GitLabCodeHost(client=client).list_prs(repo="org/repo")

    client.get_json_paginated.assert_called_once_with("projects/42/merge_requests?per_page=100", require_list=True)


def test_list_prs_unresolvable_project_returns_empty() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = None
    assert GitLabCodeHost(client=client).list_prs(repo="org/repo") == []


def test_get_pr_diff_returns_per_file_diffs() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = _project()
    client.get_json_paginated.return_value = [{"new_path": "a.py", "diff": "@@"}]
    host = GitLabCodeHost(client=client)

    result = host.get_pr_diff(repo="org/repo", pr_iid=7)

    assert result == [{"new_path": "a.py", "diff": "@@"}]
    client.get_json_paginated.assert_called_once_with(
        "projects/42/merge_requests/7/diffs?per_page=100", require_list=True
    )


def test_get_pr_diff_unresolvable_project_returns_empty() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = None
    assert GitLabCodeHost(client=client).get_pr_diff(repo="org/repo", pr_iid=7) == []


def test_list_pr_commits_returns_commits() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = _project()
    client.get_json_paginated.return_value = [{"id": "abc", "message": "fix"}]
    host = GitLabCodeHost(client=client)

    result = host.list_pr_commits(repo="org/repo", pr_iid=7)

    assert result == [{"id": "abc", "message": "fix"}]
    client.get_json_paginated.assert_called_once_with("projects/42/merge_requests/7/commits?per_page=100")


def test_list_pr_commits_unresolvable_project_returns_empty() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = None
    assert GitLabCodeHost(client=client).list_pr_commits(repo="org/repo", pr_iid=7) == []


def test_get_repo_returns_project_metadata() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = _project()
    result = GitLabCodeHost(client=client).get_repo(repo="org/repo")

    assert result == {
        "id": 42,
        "path_with_namespace": "org/repo",
        "short_name": "repo",
        "default_branch": "main",
    }


def test_get_repo_unresolvable_project_returns_structured_error() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = None
    assert GitLabCodeHost(client=client).get_repo(repo="org/missing") == {
        "error": "Could not resolve project: org/missing"
    }


# --- F8.2 resolve_project error semantics ------------------------------------


def _response(status: int, *, json_body: object = None) -> httpx.Response:
    request = httpx.Request("GET", "https://gitlab.example.com/api/v4/projects/org%2Frepo")
    if json_body is not None:
        return httpx.Response(status, json=json_body, request=request)
    return httpx.Response(status, request=request)


def _api() -> GitLabAPI:
    return GitLabAPI(token="tok", base_url="https://gitlab.example.com/api/v4")


def test_resolve_project_returns_none_on_404() -> None:
    # F8.2: get_json now raises on 404 (raise_for_status); the documented
    # None-degrade for an unknown/private slug must survive that.
    api = _api()
    with patch("httpx.Client.get", return_value=_response(404)):
        assert api.resolve_project("org/repo") is None


def test_resolve_project_rejects_malformed_success_payload() -> None:
    api = _api()
    with (
        patch("httpx.Client.get", return_value=_response(200, json_body=[])),
        pytest.raises(TypeError, match="project response"),
    ):
        api.resolve_project("org/repo")


def test_resolve_project_does_not_cache_none_from_404() -> None:
    # F4.5: a 404 seen once (possibly during an outage) must not pin the slug
    # unresolvable for the process life — the next call re-resolves.
    api = _api()
    with patch("httpx.Client.get", return_value=_response(404)):
        assert api.resolve_project("org/repo") is None
    with patch("httpx.Client.get", return_value=_response(200, json_body=_PROJECT_JSON)) as second:
        assert api.resolve_project("org/repo") is not None
        second.assert_called()  # the None was NOT cached — a real request went out


def test_resolve_project_reraises_non_404_status() -> None:
    # An auth/5xx failure is an outage, never "unknown project" — it must surface.
    api = _api()
    with patch("httpx.Client.get", return_value=_response(403)), pytest.raises(httpx.HTTPStatusError):
        api.resolve_project("org/repo")


def test_resolve_project_caches_successful_resolution() -> None:
    api = _api()
    with patch("httpx.Client.get", return_value=_response(200, json_body=_PROJECT_JSON)) as first:
        assert api.resolve_project("org/repo") is not None
    with patch("httpx.Client.get", return_value=_response(500)) as second:
        # Second call is served from the project cache — no request issued.
        assert api.resolve_project("org/repo") is not None
        second.assert_not_called()
    first.assert_called()


def test_resolve_project_re_reads_a_project_setting_once_its_cache_entry_ages_out() -> None:
    api = _api()
    with (
        patch("teatree.backends.gitlab.http_client.time.monotonic", return_value=1000.0),
        patch(
            "httpx.Client.get",
            return_value=_response(200, json_body={**_PROJECT_JSON, "allow_merge_on_skipped_pipeline": False}),
        ),
    ):
        assert api.resolve_project("org/repo").allow_merge_on_skipped_pipeline is False
    with (
        patch("teatree.backends.gitlab.http_client.time.monotonic", return_value=1000.0 + 24 * 3600),
        patch(
            "httpx.Client.get",
            return_value=_response(200, json_body={**_PROJECT_JSON, "allow_merge_on_skipped_pipeline": True}),
        ),
    ):
        assert api.resolve_project("org/repo").allow_merge_on_skipped_pipeline is True


_PROJECT_JSON = {
    "id": 42,
    "path_with_namespace": "org/repo",
    "path": "repo",
    "default_branch": "main",
}


# --- F8.1 get_mr_approvals fails closed on unresolvable project --------------


def test_get_mr_approvals_fails_closed_when_project_unresolved() -> None:
    # F8.1: approvals_left=0 is MERGE-AUTHORISING. An unresolvable project must
    # fail CLOSED (one approval outstanding), never authorise the merge.
    reset_throttle()
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = None
    state = GitLabCodeHost(client=client).get_mr_approvals(repo="org/repo", pr_iid=12)
    assert state == ApprovalState(approvals_left=1, approved_by=[], unresolved_resolvable=0)
    client.get_mr_approvals.assert_not_called()


# --- F8.10 resolve_user_id_by_username url-encodes the username --------------


def test_resolve_user_id_url_encodes_username() -> None:
    api = _api()
    resp = _response(200, json_body=[{"id": 7}])
    with patch("httpx.Client.get", return_value=resp) as mock_get:
        assert api.resolve_user_id_by_username("a b+c") == 7
    called_url = mock_get.call_args.args[0]
    assert "a+b%2Bc" in called_url or "a%20b%2Bc" in called_url


# --- F8.6 cancel_pipelines paginates -----------------------------------------


def test_cancel_pipelines_walks_every_page() -> None:
    # F8.6: a busy ref with >10 in-flight pipelines must not leave the overflow
    # running. cancel_pipelines paginates rather than reading page 1 only.
    api = _api()
    page1 = [{"id": i} for i in range(1, 101)]
    page2 = [{"id": 101}]

    def _get(url: str, **_: object) -> httpx.Response:
        request = httpx.Request("GET", url)
        if "status=running" not in url:  # only the running status has pipelines
            return httpx.Response(200, json=[], headers={"x-next-page": ""}, request=request)
        if "page=2" in url:
            return httpx.Response(200, json=page2, headers={"x-next-page": ""}, request=request)
        return httpx.Response(200, json=page1, headers={"x-next-page": "2"}, request=request)

    with (
        patch("httpx.Client.get", side_effect=_get),
        patch("httpx.Client.post", return_value=_response(201, json_body={})),
    ):
        cancelled = api.cancel_pipelines(42, "main", statuses=("running",))
    assert len(cancelled) == 101
    assert 101 in cancelled


# --- F8.7 get_draft_notes_count paginates ------------------------------------


def test_get_draft_notes_count_paginates() -> None:
    api = _api()
    page1 = [{"id": i} for i in range(100)]
    page2 = [{"id": 100}, {"id": 101}]
    with patch("httpx.Client.get", side_effect=_two_page_http_side_effect(page1, page2)):
        assert api.get_draft_notes_count(42, 7) == 102


# --- F8.9 list_recently_merged_mrs single page without cutoff ----------------


def test_list_recently_merged_without_cutoff_reads_one_page() -> None:
    # F8.9: without updated_after, only the most-recent page is fetched — not a
    # walk to _MAX_PAGES (which read up to 10k rows every tick).
    api = _api()
    request = httpx.Request("GET", "https://gitlab.example.com/api/v4/merge_requests")

    def _get(url: str, **_: object) -> httpx.Response:
        # Advertise a next page; the single-page read must ignore it.
        return httpx.Response(200, json=[{"iid": 1}], headers={"x-next-page": "2"}, request=request)

    with patch("httpx.Client.get", side_effect=_get) as mock_get:
        result = api.list_recently_merged_mrs("alice")
    assert result == [{"iid": 1}]
    assert mock_get.call_count == 1


def test_list_recently_merged_with_cutoff_paginates() -> None:
    api = _api()
    page1 = [{"iid": i} for i in range(100)]
    page2 = [{"iid": 100}]
    with patch("httpx.Client.get", side_effect=_two_page_http_side_effect(page1, page2)):
        result = api.list_recently_merged_mrs("alice", updated_after="2026-01-01T00:00:00Z")
    assert len(result) == 101


def _draft_host(client: MagicMock) -> GitLabCodeHost:
    client.resolve_project.return_value = _project()
    return GitLabCodeHost(client=client)


def test_fetch_pr_draft_state_reads_the_draft_flag_over_http() -> None:
    """The draft probe must NOT shell out to ``glab`` — that binary is absent headless."""
    client = MagicMock(spec=GitLabAPI)
    client.get_json.return_value = {"draft": True}

    assert _draft_host(client).fetch_pr_draft_state(slug="org/repo", pr_id=12) is DraftState.DRAFT
    client.get_json.assert_called_once_with("projects/42/merge_requests/12")


def test_fetch_pr_draft_state_confirms_a_non_draft() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.get_json.return_value = {"draft": False}

    assert _draft_host(client).fetch_pr_draft_state(slug="org/repo", pr_id=12) is DraftState.NOT_DRAFT


def test_fetch_pr_draft_state_unresolvable_project_is_unknown() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = None
    client.resolve_project_from_remote.return_value = None

    assert GitLabCodeHost(client=client).fetch_pr_draft_state(slug="org/repo", pr_id=12) is DraftState.UNKNOWN


@pytest.mark.parametrize(
    "failure",
    [
        BackendResolutionError("no token"),
        httpx.ConnectError("down"),
        httpx.HTTPStatusError("503", request=httpx.Request("GET", "https://x"), response=httpx.Response(503)),
        ValueError("not json"),
    ],
    ids=["no-token", "transport", "status", "body"],
)
def test_fetch_pr_draft_state_read_failure_is_unknown_not_non_draft(failure: Exception) -> None:
    """A read that RAISED is not a live MR — the consumers refuse on UNKNOWN."""
    client = MagicMock(spec=GitLabAPI)
    client.get_json.side_effect = failure

    assert _draft_host(client).fetch_pr_draft_state(slug="org/repo", pr_id=12) is DraftState.UNKNOWN


@pytest.mark.parametrize("failure", [KeyError("id"), TypeError("not a dict")], ids=["no-id", "shape"])
def test_fetch_pr_draft_state_unreadable_project_is_unknown(failure: Exception) -> None:
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.side_effect = failure

    assert GitLabCodeHost(client=client).fetch_pr_draft_state(slug="org/repo", pr_id=12) is DraftState.UNKNOWN


def test_fetch_pr_draft_state_lets_a_programming_error_surface() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.get_json.side_effect = AttributeError("renamed field")

    with pytest.raises(AttributeError, match="renamed field"):
        _draft_host(client).fetch_pr_draft_state(slug="org/repo", pr_id=12)


def test_fetch_pr_draft_state_non_dict_payload_is_unknown() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.get_json.return_value = []

    assert _draft_host(client).fetch_pr_draft_state(slug="org/repo", pr_id=12) is DraftState.UNKNOWN


@pytest.mark.parametrize("payload", [{"iid": 12}, {"iid": 12, "draft": None}], ids=["missing", "null"])
def test_fetch_pr_draft_state_without_a_draft_flag_is_unknown_not_non_draft(payload: dict[str, object]) -> None:
    client = MagicMock(spec=GitLabAPI)
    client.get_json.return_value = payload

    assert _draft_host(client).fetch_pr_draft_state(slug="org/repo", pr_id=12) is DraftState.UNKNOWN


class TestCreatePrSetsReviewersAtomically:
    """``reviewer_ids`` rides the create POST, so the MR is never open unreviewed.

    GitLab's ``POST /merge_requests`` takes ``reviewer_ids`` natively. Assigning
    in a second call would leave a window where the MR exists with no reviewer —
    and would need a reviewer-assignment surface the gate refuses.
    """

    @staticmethod
    def _host_with(*, resolved: dict[str, int]) -> tuple[GitLabCodeHost, MagicMock]:
        client = _client_for_create()
        client.post_json.return_value = {"iid": 9}
        client.resolve_user_id_by_username.side_effect = lambda name: resolved.get(name, 0)
        return GitLabCodeHost(client=client), client

    @staticmethod
    def _spec(reviewers: list[str]) -> PullRequestSpec:
        return PullRequestSpec(
            repo="org/repo",
            branch="feature",
            title="feat: thing",
            description="body",
            reviewers=reviewers,
        )

    def test_usernames_are_resolved_into_reviewer_ids(self) -> None:
        host, client = self._host_with(resolved={"alice": 11, "bob": 22})

        host.create_pr(self._spec(["alice", "bob"]))

        assert client.post_json.call_args[0][1]["reviewer_ids"] == [11, 22]

    def test_an_unresolvable_username_degrades_to_no_reviewer(self) -> None:
        host, client = self._host_with(resolved={})

        result = host.create_pr(self._spec(["ghost"]))

        assert result == {"iid": 9}
        assert "reviewer_ids" not in client.post_json.call_args[0][1]

    def test_a_resolvable_reviewer_survives_an_unresolvable_sibling(self) -> None:
        host, client = self._host_with(resolved={"alice": 11})

        host.create_pr(self._spec(["ghost", "alice"]))

        assert client.post_json.call_args[0][1]["reviewer_ids"] == [11]

    def test_an_unresolvable_username_is_reported_at_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        """The degradation is LOUD: one typo would otherwise open every MR unreviewed.

        ``resolve_user_id_by_username`` returns 0 "so callers can detect and report
        the failure" — a silent drop is indistinguishable from the policy working.
        """
        host, _ = self._host_with(resolved={"alice": 11})

        with caplog.at_level(logging.WARNING, logger="teatree.backends.gitlab.client"):
            host.create_pr(self._spec(["ghost", "alice"]))

        assert [record.levelname for record in caplog.records] == ["WARNING"]
        message = caplog.records[0].getMessage()
        assert "'ghost'" in message
        assert "pr_auto_reviewers" in message

    def test_a_fully_resolved_policy_logs_nothing(self, caplog: pytest.LogCaptureFixture) -> None:
        host, _ = self._host_with(resolved={"alice": 11, "bob": 22})

        with caplog.at_level(logging.WARNING, logger="teatree.backends.gitlab.client"):
            host.create_pr(self._spec(["alice", "bob"]))

        assert caplog.records == []


class TestFetchOpenPrUrlForBranch:
    """The open-MR probe must read over HTTP — the deploy image ships no ``glab``.

    The rule: a tool a role SHELLS OUT to has to be in the image. The GitLab arm of the shared open-PR probe
    broke that contract, so inside the container every probe came back UNKNOWN, the orphan
    guard reported ``pr_unknown``, and ``pr ensure-pr`` returned ``owed: True`` having
    created nothing — no MR could be opened from the container at all. That in turn drove
    agents to a host ``glab``, which holds the HUMAN token, producing MRs their author can
    never approve.

    Tri-state as ``str | None``, the encoding ``PrProbe.url_or_none_on_unknown`` already
    uses across this codebase: the url is FOUND, ``""`` is NONE, ``None`` is UNKNOWN.
    """

    @staticmethod
    def _host(client: MagicMock) -> GitLabCodeHost:
        client.resolve_project_from_remote.return_value = _project()
        client.resolve_project.return_value = _project()
        return GitLabCodeHost(client=client)

    def test_an_open_mr_is_found_over_http_with_no_subprocess(self) -> None:
        client = MagicMock(spec=GitLabAPI)
        client.get_json.return_value = [{"web_url": "https://gitlab.com/acme/widgets/-/merge_requests/7"}]

        url = self._host(client).fetch_open_pr_url_for_branch(repo="org/repo", branch="feature")

        assert url == "https://gitlab.com/acme/widgets/-/merge_requests/7"
        endpoint = client.get_json.call_args.args[0]
        assert endpoint.startswith("projects/42/merge_requests?")
        assert "source_branch=feature" in endpoint
        assert "state=opened" in endpoint

    def test_no_open_mr_is_an_empty_string_never_none(self) -> None:
        """NONE and UNKNOWN must stay apart — a fail-closed caller refuses only on UNKNOWN."""
        client = MagicMock(spec=GitLabAPI)
        client.get_json.return_value = []

        assert self._host(client).fetch_open_pr_url_for_branch(repo="org/repo", branch="feature") == ""

    def test_an_unresolvable_project_is_unknown(self) -> None:
        client = MagicMock(spec=GitLabAPI)
        client.resolve_project.return_value = None
        client.resolve_project_from_remote.return_value = None

        assert GitLabCodeHost(client=client).fetch_open_pr_url_for_branch(repo="org/repo", branch="feature") is None

    def test_a_transport_error_is_unknown_not_absence(self) -> None:
        client = MagicMock(spec=GitLabAPI)
        client.get_json.side_effect = BackendResolutionError("no token")

        assert self._host(client).fetch_open_pr_url_for_branch(repo="org/repo", branch="feature") is None

    def test_a_non_list_payload_is_unknown(self) -> None:
        client = MagicMock(spec=GitLabAPI)
        client.get_json.return_value = {"web_url": "x"}

        assert self._host(client).fetch_open_pr_url_for_branch(repo="org/repo", branch="feature") is None

    def test_a_row_carrying_no_web_url_is_unknown_not_found_with_an_empty_url(self) -> None:
        """A changed output schema must never read as verified absence."""
        client = MagicMock(spec=GitLabAPI)
        client.get_json.return_value = [{"iid": 7}]

        assert self._host(client).fetch_open_pr_url_for_branch(repo="org/repo", branch="feature") is None

    def test_an_empty_branch_is_unknown_without_asking_the_forge(self) -> None:
        client = MagicMock(spec=GitLabAPI)

        assert self._host(client).fetch_open_pr_url_for_branch(repo="org/repo", branch="") is None
        client.get_json.assert_not_called()

    def test_a_merged_or_closed_mr_of_the_branch_is_its_settled_request(self) -> None:
        merged = "https://gitlab.com/acme/widgets/-/merge_requests/5"
        closed = "https://gitlab.com/acme/widgets/-/merge_requests/6"
        for rows, settled in (([[{"web_url": merged}]], merged), ([[], [{"web_url": closed}]], closed), ([[], []], "")):
            client = MagicMock(spec=GitLabAPI)
            client.get_json.side_effect = rows

            assert self._host(client).fetch_settled_pr_url_for_branch(repo="org/repo", branch="feature") == settled
            states = [call.args[0] for call in client.get_json.call_args_list]
            assert ["state=merged" in states[0], *("state=closed" in state for state in states[1:])] == [True] * len(
                rows
            )


_REVIEWED_HEAD = "h" * 40
_DIFF_REFS = {"base_sha": "b" * 40, "head_sha": _REVIEWED_HEAD, "start_sha": "s" * 40}
_MR = "projects/42/merge_requests/10"


def _mr_reads(*, head_sha: str = _REVIEWED_HEAD) -> Callable[[str], dict[str, object]]:
    def get_json(endpoint: str) -> dict[str, object]:
        if endpoint == f"{_MR}/changes?access_raw_diffs=true":
            return {"changes": [{"old_path": "a.py", "new_path": "a.py", "diff": "@@ -8,0 +9,3 @@\n+x\n+y\n+z\n"}]}
        return {"diff_refs": {**_DIFF_REFS, "head_sha": head_sha}}

    return get_json


def _position(line: int = 9) -> dict[str, object]:
    return {"position_type": "text", **_DIFF_REFS, "old_path": "a.py", "new_path": "a.py", "new_line": line}


def _review(body: str, *comments: PrReviewComment) -> PrReview:
    return PrReview(commit_sha=_REVIEWED_HEAD, body=body, comments=comments, marker="<!-- m -->")


def _gitlab_host() -> tuple[GitLabCodeHost, MagicMock]:
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = _project()
    return GitLabCodeHost(client=client), client


def _reviewed_gitlab_host(*, head_sha: str = _REVIEWED_HEAD) -> tuple[GitLabCodeHost, MagicMock]:
    host, client = _gitlab_host()
    client.get_json.side_effect = _mr_reads(head_sha=head_sha)
    return host, client


def test_submit_pr_review_posts_inline_discussions_then_the_summary_last_with_the_marker() -> None:
    host, client = _reviewed_gitlab_host()
    review = _review("- log the retry", PrReviewComment(path="a.py", line=9, body="Nit: rename"))

    host.submit_pr_review(repo="org/repo", pr_iid=10, review=review)

    assert [call.args for call in client.post_json.call_args_list] == [
        (f"{_MR}/discussions", {"body": "Nit: rename", "position": _position()}),
        (f"{_MR}/notes", {"body": "- log the retry\n\n<!-- m -->"}),
    ]


def test_a_review_reads_the_mr_and_its_changes_once_whatever_its_comment_count() -> None:
    host, client = _reviewed_gitlab_host()
    review = _review("s", *(PrReviewComment(path="a.py", line=line, body=f"c{line}") for line in (9, 10, 11)))

    host.submit_pr_review(repo="org/repo", pr_iid=10, review=review)

    assert [call.args[0] for call in client.get_json.call_args_list] == [_MR, f"{_MR}/changes?access_raw_diffs=true"]
    assert [call.args[1].get("position") for call in client.post_json.call_args_list] == [
        _position(9),
        _position(10),
        _position(11),
        None,
    ]


def test_with_no_summary_the_marker_rides_the_last_inline_comment() -> None:
    host, client = _reviewed_gitlab_host()
    review = _review("", PrReviewComment(path="a.py", line=9, body="x"), PrReviewComment(path="a.py", line=9, body="y"))

    host.submit_pr_review(repo="org/repo", pr_iid=10, review=review)

    bodies = [call.args[1]["body"] for call in client.post_json.call_args_list]
    assert bodies == ["x", "y\n\n<!-- m -->"]
    assert all(call.args[0].endswith("/discussions") for call in client.post_json.call_args_list)


def test_a_summary_only_review_reads_no_diff() -> None:
    host, client = _reviewed_gitlab_host()

    host.submit_pr_review(repo="org/repo", pr_iid=10, review=_review("s"))

    client.get_json.assert_not_called()


def test_a_comment_on_a_line_the_diff_cannot_anchor_joins_the_summary_note() -> None:
    host, client = _reviewed_gitlab_host()
    review = _review(
        "s", PrReviewComment(path="a.py", line=9, body="x"), PrReviewComment(path="a.py", line=99, body="Blocker: y")
    )

    host.submit_pr_review(repo="org/repo", pr_iid=10, review=review)

    assert [call.args for call in client.post_json.call_args_list] == [
        (f"{_MR}/discussions", {"body": "x", "position": _position()}),
        (f"{_MR}/notes", {"body": "s\n- `a.py:99`: Blocker: y\n\n<!-- m -->"}),
    ]


def test_submit_pr_review_refuses_a_moved_head() -> None:
    host, client = _reviewed_gitlab_host(head_sha="n" * 40)

    with pytest.raises(ValueError, match="head moved"):
        host.submit_pr_review(repo="org/repo", pr_iid=10, review=_review("s", PrReviewComment("a.py", 9, "x")))

    client.post_json.assert_not_called()


def test_a_failure_after_a_post_landed_is_a_partial_publish() -> None:
    host, client = _reviewed_gitlab_host()
    client.post_json.side_effect = [{"id": 1}, RuntimeError("502")]

    with pytest.raises(PartialReviewPublishError) as exc:
        host.submit_pr_review(repo="org/repo", pr_iid=10, review=_review("s", PrReviewComment("a.py", 9, "x")))

    assert (exc.value.landed, exc.value.total) == (1, 2)


def test_a_failure_before_anything_landed_is_the_forge_error_itself() -> None:
    host, client = _gitlab_host()
    client.post_json.side_effect = RuntimeError("502")

    with pytest.raises(RuntimeError, match="502"):
        host.submit_pr_review(repo="org/repo", pr_iid=10, review=_review("s"))


def test_an_empty_review_posts_nothing() -> None:
    host, client = _gitlab_host()
    assert "nothing to post" in str(host.submit_pr_review(repo="org/repo", pr_iid=10, review=_review(""))["error"])
    client.post_json.assert_not_called()


def test_find_pr_review_reads_the_marker_from_the_notes() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = _project()
    client.get_json_paginated.return_value = [{"body": "hello"}, {"body": "x <!-- m -->"}]
    host = GitLabCodeHost(client=client)

    assert host.find_pr_review(repo="org/repo", pr_iid=10, marker="<!-- m -->")
    assert not host.find_pr_review(repo="org/repo", pr_iid=10, marker="<!-- other -->")


def test_submit_pr_review_returns_error_when_project_not_resolved() -> None:
    client = MagicMock(spec=GitLabAPI)
    client.resolve_project.return_value = None
    host = GitLabCodeHost(client=client)

    result = host.submit_pr_review(repo="org/unknown", pr_iid=1, review=_review("s"))

    assert result == {"error": "Could not resolve project: org/unknown"}


def test_get_pr_file_diffs_reads_the_raw_changes_by_old_and_new_path() -> None:
    host, client = _gitlab_host()
    client.get_json.return_value = {
        "changes": [
            {"old_path": "a.py", "new_path": "a.py", "diff": "@@ +x"},
            {"old_path": "old.py", "new_path": "new.py", "diff": "@@ +y"},
            "junk",
        ]
    }

    assert host.get_pr_file_diffs(repo="org/repo", pr_iid=10) == {"a.py": "@@ +x", "old.py": "@@ +y", "new.py": "@@ +y"}
    client.get_json.assert_called_once_with("projects/42/merge_requests/10/changes?access_raw_diffs=true")


def test_get_pr_file_diffs_raises_rather_than_reading_an_unusable_answer_as_no_diff() -> None:
    host, client = _gitlab_host()
    client.get_json.return_value = {"message": "403 Forbidden"}
    with pytest.raises(TypeError, match="changes"):
        host.get_pr_file_diffs(repo="org/repo", pr_iid=10)

    client.resolve_project.return_value = None
    with pytest.raises(ValueError, match="Could not resolve project: org/unknown"):
        host.get_pr_file_diffs(repo="org/unknown", pr_iid=10)


def test_get_pr_file_diffs_distinguishes_withheld_patches_from_empty_patches() -> None:
    host, client = _gitlab_host()
    client.get_json.return_value = {
        "changes": [
            {"old_path": "old.py", "new_path": "new.py", "collapsed": True, "diff": ""},
            {"new_path": "large.py", "too_large": True, "diff": ""},
            {"new_path": "unknown.py"},
            {"new_path": "empty.py", "diff": ""},
        ]
    }

    assert host.get_pr_file_diffs(repo="org/repo", pr_iid=10) == {
        "old.py": None,
        "new.py": None,
        "large.py": None,
        "unknown.py": None,
        "empty.py": "",
    }
