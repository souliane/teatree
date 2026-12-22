"""Tests for backend protocol structural typing."""

from teatree.core.backend_protocols import (
    ApprovalState,
    CIService,
    CodeHostBackend,
    DraftState,
    ForgeAccount,
    ForgeMergeResult,
    IssueCloseReason,
    IssueResolutionSpec,
    MessagingBackend,
    PipelineRead,
    PrMergeState,
    PrMessage,
    PrOpenState,
    PrReview,
    PullRequestHead,
    PullRequestSpec,
    ReviewState,
    UploadVerification,
)
from teatree.core.evidence.forge_content import PrCarriers, PrContentSnapshot
from teatree.types import RawAPIDict


class _FakeCIService:
    def cancel_pipelines(self, *, project: str, ref: str) -> list[int]:
        _ = (project, ref)
        return []

    def fetch_pipeline_errors(self, *, project: str, ref: str) -> PipelineRead:
        _ = (project, ref)
        return PipelineRead()

    def fetch_failed_tests(self, *, project: str, ref: str) -> PipelineRead:
        _ = (project, ref)
        return PipelineRead()

    def trigger_pipeline(
        self,
        *,
        project: str,
        ref: str,
        variables: dict[str, str] | None = None,
    ) -> dict[str, object]:
        _ = (project, ref, variables)
        return {}

    def quality_check(self, *, project: str, ref: str) -> dict[str, object]:
        _ = (project, ref)
        return {}


class _FakeCodeHost:
    forge = "gitlab"

    def may_write_repository(self, *, repo: str, login: str) -> bool:
        _ = (repo, login)
        return False

    def create_pr(self, spec: PullRequestSpec) -> dict[str, object]:
        _ = spec
        return {}

    def current_user(self) -> str:
        return ""

    def signed_in_account(self) -> ForgeAccount:
        return ForgeAccount("", "", "")

    def is_assignable(self, *, repo: str, login: str) -> bool:
        _ = repo, login
        return True

    def list_my_prs(self, *, author: str) -> list[dict[str, object]]:
        _ = author
        return []

    def list_my_merged_prs(self, *, author: str) -> list[dict[str, object]]:
        _ = author
        return []

    def list_review_requested_prs(self, *, reviewer: str) -> list[dict[str, object]]:
        _ = reviewer
        return []

    def list_prs(self, *, repo: str, state: str = "", author: str = "") -> list[dict[str, object]]:
        _ = (repo, state, author)
        return []

    def list_merged_prs_since(self, *, repo: str, since: str) -> list[dict[str, object]]:
        _ = (repo, since)
        return []

    def list_unshipped_branches(self, *, repo: str, prefix: str) -> list[str]:
        _ = (repo, prefix)
        return []

    def get_pr_diff(self, *, repo: str, pr_iid: int) -> list[dict[str, object]]:
        _ = (repo, pr_iid)
        return []

    def list_pr_commits(self, *, repo: str, pr_iid: int) -> list[dict[str, object]]:
        _ = (repo, pr_iid)
        return []

    def get_repo(self, *, repo: str) -> dict[str, object]:
        _ = repo
        return {}

    def get_review_state(self, *, pr_url: str, reviewer: str) -> ReviewState:
        _ = (pr_url, reviewer)
        return ReviewState.NONE

    def get_pr_open_state(self, *, pr_url: str) -> PrOpenState:
        _ = pr_url
        return PrOpenState.UNKNOWN

    def get_pr_review_request_logins(self, *, pr_url: str, by_hand: bool = False) -> tuple[str, ...] | None:
        _ = pr_url, by_hand
        return None

    def get_pr_author(self, *, pr_url: str) -> str:
        _ = pr_url
        return ""

    def fetch_open_pr_url_for_branch(self, *, repo: str, branch: str) -> str | None:
        _ = (repo, branch)
        return ""

    def fetch_settled_pr_url_for_branch(self, *, repo: str, branch: str) -> str | None:
        _ = (repo, branch)
        return ""

    def post_pr_comment(self, *, repo: str, pr_iid: int, body: str) -> dict[str, object]:
        _ = (repo, pr_iid, body)
        return {}

    def find_pr_review(self, *, repo: str, pr_iid: int, marker: str) -> bool:
        _ = (repo, pr_iid, marker)
        return False

    def submit_pr_review(self, *, repo: str, pr_iid: int, review: PrReview) -> dict[str, object]:
        _ = (repo, pr_iid, review)
        return {}

    def get_pr_file_diffs(self, *, repo: str, pr_iid: int) -> dict[str, str]:
        _ = (repo, pr_iid)
        return {}

    def update_pr_comment(self, *, repo: str, pr_iid: int, comment_id: int, body: str) -> dict[str, object]:
        _ = (repo, pr_iid, comment_id, body)
        return {}

    def list_pr_comments(self, *, repo: str, pr_iid: int) -> list[dict[str, object]]:
        _ = (repo, pr_iid)
        return []

    def list_pr_review_activity(self, *, repo: str, pr_iid: int) -> list[RawAPIDict]:
        _ = (repo, pr_iid)
        return []

    def get_pr_engaged_reviewers(self, *, repo: str, pr_iid: int) -> list[str]:
        _ = (repo, pr_iid)
        return []

    def list_pr_discussions(self, *, repo: str, pr_iid: int) -> list[dict[str, object]]:
        _ = (repo, pr_iid)
        return []

    def list_review_threads(self, *, repo: str, pr_iid: int) -> list[dict[str, object]]:
        _ = (repo, pr_iid)
        return []

    def create_issue_resolving_threads(self, spec: IssueResolutionSpec) -> dict[str, object]:
        _ = spec
        return {}

    def resolve_review_thread(self, *, repo: str, pr_iid: int, thread_id: str) -> dict[str, object]:
        _ = (repo, pr_iid, thread_id)
        return {"resolved": True}

    def upload_file(self, *, repo: str, filepath: str, head: PullRequestHead | None = None) -> dict[str, object]:
        _ = (repo, filepath, head)
        return {}

    def verify_upload(self, *, repo: str, upload: dict[str, object]) -> UploadVerification:
        _ = (repo, upload)
        return UploadVerification(ok=True, embed_url="")

    def repo_for_issue_url(self, issue_url: str) -> str:
        _ = issue_url
        return ""

    def get_issue(self, issue_url: str) -> dict[str, object]:
        _ = issue_url
        return {}

    def update_issue(self, *, issue_url: str, body: str) -> dict[str, object]:
        _ = (issue_url, body)
        return {}

    def edit_issue_labels(self, *, issue_url: str, add: tuple[str, ...], remove: tuple[str, ...]) -> dict[str, object]:
        _ = (issue_url, add, remove)
        return {}

    def post_issue_comment(self, *, issue_url: str, body: str) -> dict[str, object]:
        _ = (issue_url, body)
        return {}

    def list_issue_comments(self, *, issue_url: str) -> list[dict[str, object]]:
        _ = issue_url
        return []

    def update_issue_comment(self, *, issue_url: str, comment_id: int, body: str) -> dict[str, object]:
        _ = (issue_url, comment_id, body)
        return {}

    def delete_issue_comment(self, *, issue_url: str, comment_id: int) -> dict[str, object]:
        _ = (issue_url, comment_id)
        return {}

    def list_assigned_issues(
        self,
        *,
        assignee: str,
        repo_slugs: tuple[str, ...] = (),
    ) -> list[dict[str, object]]:
        _ = assignee, repo_slugs
        return []

    def list_my_assigned_issues(self) -> list[dict[str, object]]:
        return []

    def list_labeled_issues(self, *, label: str, repo_slugs: tuple[str, ...] = ()) -> list[dict[str, object]]:
        return []

    def list_authored_issues(self, *, author: str, repo_slugs: tuple[str, ...] = ()) -> list[dict[str, object]]:
        _ = author, repo_slugs
        return []

    def create_issue(
        self,
        *,
        repo: str,
        title: str,
        body: str,
        labels: list[str] | None = None,
    ) -> dict[str, object]:
        _ = (repo, title, body, labels)
        return {}

    def create_sub_issue(
        self,
        *,
        parent_url: str,
        title: str,
        body: str,
        labels: list[str] | None = None,
        child_type: str = "Task",
    ) -> dict[str, object]:
        _ = (parent_url, title, body, labels, child_type)
        return {}

    def search_open_issues(self, *, repo: str, query: str) -> list[dict[str, object]]:
        _ = (repo, query)
        return []

    def list_repo_open_issues(self, *, repo: str) -> list[dict[str, object]]:
        _ = repo
        return []

    def close_issue(self, *, issue_url: str, reason: IssueCloseReason, comment: str = "") -> dict[str, object]:
        _ = (issue_url, reason, comment)
        return {}

    def get_mr_approvals(self, *, repo: str, pr_iid: int) -> ApprovalState:
        _ = (repo, pr_iid)
        return ApprovalState(approvals_left=0, approved_by=[], unresolved_resolvable=0)

    def fetch_live_head_sha(self, *, slug: str, pr_id: int) -> str:
        _ = (slug, pr_id)
        return ""

    def fetch_pr_merge_state(self, *, slug: str, pr_id: int) -> PrMergeState:
        _ = (slug, pr_id)
        return PrMergeState(state="", merge_commit_oid="")

    def fetch_pr_draft_state(self, *, slug: str, pr_id: int) -> DraftState:
        _ = (slug, pr_id)
        return DraftState.NOT_DRAFT

    def fetch_pr_author(self, *, slug: str, pr_id: int) -> str:
        _ = (slug, pr_id)
        return ""

    def fetch_pr_ownership_facts(self, *, slug: str, pr_id: int) -> dict[str, object]:
        _ = (slug, pr_id)
        return {}

    def fetch_pr_last_push(self, *, slug: str, pr_id: int) -> None:
        _ = (slug, pr_id)

    def fetch_pr_same_repo(self, *, slug: str, pr_id: int) -> bool | None:
        _ = (slug, pr_id)
        return None

    def fetch_required_checks_rollup(self, *, slug: str, pr_id: int) -> list[dict[str, object]]:
        _ = (slug, pr_id)
        return []

    def fetch_pr_changed_paths(self, *, slug: str, pr_id: int) -> list[str]:
        _ = (slug, pr_id)
        return []

    def fetch_pr_content_snapshot(self, *, slug: str, pr_id: int) -> PrContentSnapshot:
        _ = (slug, pr_id)
        return PrContentSnapshot(unreadable="fake")

    def fetch_pr_carriers(self, *, slug: str, pr_id: int) -> PrCarriers:
        _ = (slug, pr_id)
        return PrCarriers(unreadable="fake")

    def fetch_pr_message(self, *, slug: str, pr_id: int) -> PrMessage | None:
        _ = (slug, pr_id)
        return None

    def merge_pr_squash_bound(
        self, *, slug: str, pr_id: int, expected_head_oid: str, message: PrMessage
    ) -> ForgeMergeResult:
        _ = (slug, pr_id, expected_head_oid, message)
        return ForgeMergeResult(returncode=0, stdout="", stderr="", merged_sha="")


class _FakeMessaging:
    def fetch_mentions(self, *, since: str = "") -> list[dict[str, object]]:
        _ = since
        return []

    def fetch_reactions(self, *, since: str = "") -> list[dict[str, object]]:
        _ = since
        return []

    def fetch_message(self, *, channel: str, ts: str) -> dict[str, object]:
        _ = (channel, ts)
        return {}

    def fetch_thread_replies(self, *, channel: str, thread_ts: str) -> list[dict[str, object]]:
        _ = (channel, thread_ts)
        return []

    def fetch_channel_history(self, *, channel: str, limit: int = 50) -> list[dict[str, object]]:
        _ = (channel, limit)
        return []

    def fetch_channel_history_or_refuse(self, *, channel: str, limit: int = 50) -> list[dict[str, object]]:
        _ = (channel, limit)
        return []

    def post_message(self, *, channel: str, text: str, thread_ts: str = "") -> dict[str, object]:
        _ = (channel, text, thread_ts)
        return {}

    def post_reply(self, *, channel: str, ts: str, text: str) -> dict[str, object]:
        _ = (channel, ts, text)
        return {}

    def update_message(self, *, channel: str, ts: str, text: str, blocks: list[dict[str, object]]) -> dict[str, object]:
        _ = (channel, ts, text, blocks)
        return {}

    def open_dm(self, user_id: str) -> str:
        _ = user_id
        return ""

    def get_permalink(self, *, channel: str, ts: str) -> str:
        _ = (channel, ts)
        return ""

    def react(self, *, channel: str, ts: str, emoji: str) -> dict[str, object]:
        _ = (channel, ts, emoji)
        return {}

    def post_routed(self, *, channel: str, text: str, thread_ts: str = "", as_bot: bool = False) -> dict[str, object]:
        _ = (channel, text, thread_ts)
        return {}

    def react_routed(self, *, channel: str, ts: str, emoji: str, as_bot: bool = False) -> dict[str, object]:
        _ = (channel, ts, emoji)
        return {}

    def resolve_user_id(self, handle: str) -> str:
        _ = handle
        return ""

    def resolve_unique_active_user_id(self, handle: str) -> str:
        _ = handle
        return ""

    def is_human_user(self, user_id: str) -> bool:
        return False

    def resolve_usergroup_id(self, handle: str) -> str:
        _ = handle
        return ""

    def auth_test(self) -> dict[str, object]:
        return {}


def test_ci_service_protocol_is_structural() -> None:
    assert isinstance(_FakeCIService(), CIService)


def test_code_host_backend_protocol_is_structural() -> None:
    assert isinstance(_FakeCodeHost(), CodeHostBackend)


def test_code_host_without_forge_is_not_backend() -> None:
    methods = {
        name: value for name, value in vars(_FakeCodeHost).items() if not name.startswith("__") and name != "forge"
    }
    host_without_forge = type("HostWithoutForge", (), methods)()

    assert not isinstance(host_without_forge, CodeHostBackend)


def test_messaging_backend_protocol_is_structural() -> None:
    assert isinstance(_FakeMessaging(), MessagingBackend)


def test_non_conforming_class_is_not_ci_service() -> None:
    class NotACIService:
        pass

    assert not isinstance(NotACIService(), CIService)


def test_non_conforming_class_is_not_code_host() -> None:
    class NotACodeHost:
        pass

    assert not isinstance(NotACodeHost(), CodeHostBackend)


def test_non_conforming_class_is_not_messaging_backend() -> None:
    class NotAMessaging:
        pass

    assert not isinstance(NotAMessaging(), MessagingBackend)
