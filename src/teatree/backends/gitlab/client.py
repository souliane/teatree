import datetime as dt
import logging
from typing import TYPE_CHECKING, cast
from urllib.parse import urlparse

from teatree.backends.gitlab import api as _gitlab_api
from teatree.backends.gitlab import issue_notes as _issue_notes
from teatree.backends.gitlab import issue_ops as _issue_ops
from teatree.backends.gitlab import issue_relations as _issue_relations
from teatree.backends.gitlab import merge_rpc as _gitlab_merge_rpc
from teatree.backends.gitlab import pr_reads as _pr_reads
from teatree.backends.gitlab import subissues as _subissues
from teatree.backends.gitlab import uploads as _uploads
from teatree.backends.gitlab.api import GitLabAPI, ProjectInfo
from teatree.backends.gitlab.discussions import _count_unresolved_resolvable_threads, _read_int
from teatree.backends.gitlab.mr_edits import MR_URL_RE as _MR_URL_RE
from teatree.backends.gitlab.mr_edits import edit_merge_request
from teatree.backends.gitlab.pr_create import create_pr as create_gitlab_pr
from teatree.backends.gitlab.pr_notes import GitLabMrNotes
from teatree.backends.gitlab.project_access import may_write
from teatree.backends.gitlab.reads import list_pr_commits as _list_pr_commits
from teatree.backends.review_requests import review_request_logins
from teatree.core.backend_protocols import (
    ApprovalState,
    DraftState,
    ForgeAccount,
    ForgeMergeResult,
    IssueCloseReason,
    IssueResolutionSpec,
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
from teatree.core.self_forge_identities import ExternalIssueRefusedError, require_self_authored_issue
from teatree.types import ForgeListing, RawAPIDict
from teatree.utils.forge import GITLAB_API_URL
from teatree.utils.throttled_log import warn_throttled

if TYPE_CHECKING:
    from teatree.backends.gitlab.payloads import GitLabMergeRequestSummary

logger = logging.getLogger(__name__)

GITLAB_MR_STATE_MAP: dict[str, PrOpenState] = {
    "opened": PrOpenState.OPEN,
    "merged": PrOpenState.MERGED,
    "closed": PrOpenState.CLOSED,
    "locked": PrOpenState.CLOSED,
}


def get_client(*, token: str = "", base_url: str = "") -> GitLabAPI:
    """Build a ``GitLabAPI`` from explicit credentials.

    When *token* is empty the ``GitLabAPI`` default (env-var fallback) is used.
    Resolves ``GitLabAPI`` through the module attribute so test patches that
    rebind ``teatree.backends.gitlab.api.GitLabAPI`` apply here too.
    """
    return _gitlab_api.GitLabAPI(token=token, base_url=base_url or GITLAB_API_URL)


# ast-grep-ignore: ac-django-no-complexity-suppressions
class GitLabCodeHost:  # noqa: PLR0904 — method count reflects the CodeHostBackend Protocol surface, not poor encapsulation.
    forge: str = "gitlab"

    def __init__(
        self,
        *,
        client: GitLabAPI | None = None,
        token: str = "",
        base_url: str = "",
    ) -> None:
        self._client = client or get_client(token=token, base_url=base_url)
        self._notes = GitLabMrNotes(self._client, self._resolve_project)

    @property
    def client(self) -> GitLabAPI:
        """Underlying ``GitLabAPI``.

        Exposed for ``GitLabSyncBackend`` and other GitLab-specific consumers
        that need calls outside the cross-host Protocol surface (pipeline
        status, approvals, discussions, draft notes count, terminal-state PR
        scans). Cross-host code paths must keep using the Protocol methods.
        """
        return self._client

    def create_pr(self, spec: PullRequestSpec) -> RawAPIDict:
        project = self._resolve_project(spec.repo)
        if project is None:
            return {"error": f"Could not resolve project: {spec.repo}"}

        return create_gitlab_pr(self._client, project, spec)

    def current_user(self) -> str:
        """Return the authenticated GitLab username."""
        return self._client.current_username()

    def signed_in_account(self) -> ForgeAccount:
        read = self._client.get_json("user")
        user = read if isinstance(read, dict) else {}
        # The address GitLab signs the commits it makes for this account with; the primary one when none is set apart.
        address = str(user.get("commit_email") or user.get("email") or "")
        return ForgeAccount(str(user.get("username") or ""), str(user.get("name") or ""), address)

    def is_assignable(self, *, repo: str, login: str) -> bool:  # noqa: PLR6301 — CodeHostBackend Protocol surface.
        """GitLab's MR create tolerates a non-member assignee, so no probe."""
        del repo, login
        return True

    def intake_request_listing(self, *, author: str, merged: bool) -> ForgeListing:
        return self._client.intake_request_listing(author=author, merged=merged)

    def list_my_prs(self, *, author: str, updated_after: str | None = None, enrich: bool = True) -> list[RawAPIDict]:
        listed = self._client.list_all_open_mrs(author, updated_after=updated_after)
        if not enrich:
            return listed
        return [_pr_reads.enrich_mr_pipeline(self._client, mr) for mr in listed]

    def list_my_merged_prs(self, *, author: str, updated_after: str | None = None) -> list[RawAPIDict]:
        return self._client.list_recently_merged_mrs(author, updated_after=updated_after)

    def list_review_requested_prs(
        self,
        *,
        reviewer: str,
        updated_after: str | None = None,
    ) -> list[RawAPIDict]:
        return self._client.list_open_mrs_as_reviewer(reviewer, updated_after=updated_after)

    def list_assigned_issues(self, *, assignee: str, repo_slugs: tuple[str, ...] = ()) -> list[RawAPIDict]:
        """Open issues assigned to *assignee* in each of *repo_slugs*; an empty scope raises."""
        return self._client.list_open_issues_for_assignee(assignee, project_slugs=repo_slugs)

    def list_my_assigned_issues(self) -> list[RawAPIDict]:
        return self._client.list_open_issues_assigned_to_me()

    def list_authored_issues(self, *, author: str, repo_slugs: tuple[str, ...] = ()) -> list[RawAPIDict]:
        """Open issues *author* FILED in each of *repo_slugs*; an empty scope raises — intake query."""
        return self._client.list_open_issues_for_author(author, project_slugs=repo_slugs)

    def list_labeled_issues(self, *, label: str, repo_slugs: tuple[str, ...] = ()) -> list[RawAPIDict]:
        """Open issues carrying *label* in each of *repo_slugs*; an empty scope raises."""
        return self._client.list_open_issues_for_label(label, project_slugs=repo_slugs)

    def list_prs(self, *, repo: str, state: str = "", author: str = "") -> list[RawAPIDict]:
        return _pr_reads.list_project_prs(self._client, self._resolve_project(repo), state=state, author=author)

    def list_merged_prs_since(self, *, repo: str, since: str) -> list[RawAPIDict]:
        """MRs on *repo* merged at or after ISO-8601 *since* — raises rather than degrading."""
        return _pr_reads.list_project_merged_prs_since(
            self._client,
            self._resolve_project(repo),
            repo=repo,
            since=since,
        )

    def list_unshipped_branches(self, *, repo: str, prefix: str) -> list[str]:
        return _pr_reads.list_unshipped_branches(self._client, self._resolve_project(repo), repo=repo, prefix=prefix)

    def get_pr_diff(self, *, repo: str, pr_iid: int) -> list[RawAPIDict]:
        return _pr_reads.project_pr_diff(self._client, self._resolve_project(repo), pr_iid=pr_iid)

    def get_pr_file_diffs(self, *, repo: str, pr_iid: int) -> dict[str, str | None]:
        project = self._resolve_project(repo)
        if project is None:
            msg = f"Could not resolve project: {repo}"
            raise ValueError(msg)
        return _pr_reads.project_pr_file_diffs(self._client, project, pr_iid=pr_iid)

    def list_pr_commits(self, *, repo: str, pr_iid: int) -> list[RawAPIDict]:
        return _list_pr_commits(self._client, self._resolve_project(repo), pr_iid=pr_iid)

    def get_repo(self, *, repo: str) -> RawAPIDict:
        return _pr_reads.repo_metadata(self._resolve_project(repo), repo=repo)

    def may_write_repository(self, *, repo: str, login: str) -> bool:
        return may_write(self._client, self._resolve_project(repo), login)

    def create_issue(self, *, repo: str, title: str, body: str, labels: list[str] | None = None) -> RawAPIDict:
        """Open a GitLab issue on *repo* and return the created payload."""
        spec = _issue_ops.NewIssue(repo=repo, title=title, body=body, labels=labels or [])
        return _issue_ops.create_issue(self._client, self._resolve_project(repo), spec)

    def create_issue_resolving_threads(self, spec: "IssueResolutionSpec") -> RawAPIDict:
        return _issue_ops.create_issue_resolving_threads(self._client, self._resolve_project(spec.repo), spec)

    def create_sub_issue(
        self,
        *,
        parent_url: str,
        title: str,
        body: str,
        labels: list[str] | None = None,
        child_type: str = "Task",
    ) -> RawAPIDict:
        """Create a child work item under the parent at *parent_url*.

        The three-hop create/convert/nest dance lives in ``subissues`` with the
        GraphQL helpers it drives; ``create_issue`` is handed in so the child's
        first hop reuses this host's leak-scrubbed create path. A colleague's
        ticket is refused before any hop runs — nesting a child
        under it is a mutation of that ticket's hierarchy same as an edit.
        """
        try:
            require_self_authored_issue(host=self, issue_url=parent_url)
        except ExternalIssueRefusedError as exc:
            return {"error": str(exc)}
        spec = _subissues.ChildSpec(parent_url=parent_url, title=title, body=body, labels=labels, child_type=child_type)
        return _subissues.create_child(self._client, self.create_issue, spec)

    def search_open_issues(self, *, repo: str, query: str) -> list[RawAPIDict]:
        """Return open issues on *repo* whose title/description match *query*."""
        return _issue_ops.search_open_issues(self._client, self._resolve_project(repo), query=query)

    def list_repo_open_issues(self, *, repo: str) -> list[RawAPIDict]:
        """Every open issue on *repo*, all pages — the create-dedupe landscape."""
        return _issue_ops.list_repo_open_issues(self._client, self._resolve_project(repo))

    def post_pr_comment(self, *, repo: str, pr_iid: int, body: str) -> RawAPIDict:
        return self._notes.post_comment(repo=repo, pr_iid=pr_iid, body=body)

    def update_pr_comment(self, *, repo: str, pr_iid: int, comment_id: int, body: str) -> RawAPIDict:
        return self._notes.update_comment(repo=repo, pr_iid=pr_iid, comment_id=comment_id, body=body)

    def list_pr_comments(self, *, repo: str, pr_iid: int) -> list[RawAPIDict]:
        return self._notes.list_comments(repo=repo, pr_iid=pr_iid)

    def list_pr_review_activity(self, *, repo: str, pr_iid: int) -> list[RawAPIDict]:
        project = self._resolve_project(repo)
        if project is None:
            msg = "Cannot read review activity for unresolved project"
            raise ValueError(msg)
        base = f"projects/{project.project_id}/merge_requests/{pr_iid}"
        approvals = self._client.get_json(f"{base}/approvals")
        if not isinstance(approvals, dict) or not isinstance(approvals.get("approved_by"), list):
            msg = "Unreadable review approvals"
            raise TypeError(msg)
        activity = self._client.get_json_paginated(f"{base}/notes?per_page=100", require_list=True)
        for entry in approvals["approved_by"]:
            if not isinstance(entry, dict) or not isinstance(entry.get("user"), dict):
                msg = "Unreadable review approver"
                raise TypeError(msg)
            activity.append({"author": entry["user"], "state": "APPROVED"})
        return self._client.mark_bot_authors(activity)

    def get_pr_engaged_reviewers(self, *, repo: str, pr_iid: int) -> list[str]:
        return _pr_reads.project_engaged_reviewers(self._client, self._resolve_project(repo), repo=repo, pr_iid=pr_iid)

    def find_pr_review(self, *, repo: str, pr_iid: int, marker: str) -> bool:
        return self._notes.find_review(repo=repo, pr_iid=pr_iid, marker=marker)

    def submit_pr_review(self, *, repo: str, pr_iid: int, review: PrReview) -> RawAPIDict:
        return self._notes.submit_review(repo=repo, pr_iid=pr_iid, review=review)

    def list_review_threads(self, *, repo: str, pr_iid: int) -> list[RawAPIDict]:
        return self._notes.list_review_threads(repo=repo, pr_iid=pr_iid)

    def resolve_review_thread(self, *, repo: str, pr_iid: int, thread_id: str) -> RawAPIDict:
        return self._notes.resolve_review_thread(repo=repo, pr_iid=pr_iid, thread_id=thread_id)

    def list_pr_discussions(self, *, repo: str, pr_iid: int) -> list[RawAPIDict]:
        return self._notes.list_discussions(repo=repo, pr_iid=pr_iid)

    def upload_file(self, *, repo: str, filepath: str, head: PullRequestHead | None = None) -> RawAPIDict:
        _ = head  # an upload belongs to the project it is posted on
        return _uploads.upload_file(self._client, project=self._resolve_project(repo), repo=repo, filepath=filepath)

    def verify_upload(self, *, repo: str, upload: RawAPIDict) -> UploadVerification:
        """Existence-check an upload; the embed is the relative claimable ref.

        Delegates to :func:`teatree.backends.gitlab.uploads.verify_upload` (which
        cross-checks the project id and returns the relative ``/uploads/...``
        reference GitLab claims on save), keeping this host on the Protocol surface.
        """
        return _uploads.verify_upload(self._client, project=self._resolve_project(repo), upload=upload)

    def get_review_state(self, *, pr_url: str, reviewer: str) -> ReviewState:
        """Return *reviewer*'s current review state on the MR at *pr_url*.

        GitLab does not expose a per-reviewer review timeline, so we infer
        state from the MR's approval list and reviewer assignment. When the
        reviewer's username is in ``approved_by``, they are ``APPROVED``;
        when they are still a requested reviewer but not in ``approved_by``
        they are ``PENDING`` (a fresh re-request, or an approval that the
        forge dropped on force-push). Unparsable URLs yield ``NONE``.
        """
        path = urlparse(pr_url).path
        match = _MR_URL_RE.match(path)
        if match is None or not reviewer:
            return ReviewState.NONE

        project = self._client.resolve_project(match["path"])
        if project is None:
            return ReviewState.NONE

        approvals = self._client.get_mr_approvals(project.project_id, int(match["iid"]))
        approved_by = approvals.get("approved_by")
        if isinstance(approved_by, list) and reviewer in approved_by:
            return ReviewState.APPROVED

        mr = self._client.get_json(f"projects/{project.project_id}/merge_requests/{match['iid']}")
        if isinstance(mr, dict):
            reviewers = cast("GitLabMergeRequestSummary", mr).get("reviewers")
            if isinstance(reviewers, list):
                for entry in reviewers:
                    if isinstance(entry, dict) and entry.get("username") == reviewer:
                        return ReviewState.PENDING
        return ReviewState.NONE

    def get_pr_open_state(self, *, pr_url: str) -> PrOpenState:
        """Return whether the MR at *pr_url* is genuinely open/merged/closed.

        Fetches the MR's real ``state`` field. ``opened`` → OPEN, ``merged``
        → MERGED, ``closed``/``locked`` → CLOSED. Any exception, unresolvable
        project, unparsable URL, or non-dict / unrecognised payload →
        ``UNKNOWN`` so the orphan sweep fails open (never reaps on doubt).
        """
        match = _MR_URL_RE.match(urlparse(pr_url).path)
        if match is None:
            return PrOpenState.UNKNOWN
        try:
            project = self._client.resolve_project(match["path"])
            if project is None:
                return PrOpenState.UNKNOWN
            mr = self._client.get_json(f"projects/{project.project_id}/merge_requests/{match['iid']}")
        except Exception:  # noqa: BLE001 — fail open: any failure must NOT reap a live review.
            return PrOpenState.UNKNOWN
        if not isinstance(mr, dict):
            return PrOpenState.UNKNOWN
        state = cast("GitLabMergeRequestSummary", mr).get("state")
        if not isinstance(state, str):
            return PrOpenState.UNKNOWN
        return GITLAB_MR_STATE_MAP.get(state, PrOpenState.UNKNOWN)

    def get_pr_review_request_logins(self, *, pr_url: str, by_hand: bool = False) -> tuple[str, ...] | None:
        _ = by_hand
        match = _MR_URL_RE.match(urlparse(pr_url).path)
        if match is None:
            return None
        project = self._client.resolve_project(match["path"])
        if project is None:
            return None
        mr = self._client.get_json(f"projects/{project.project_id}/merge_requests/{match['iid']}")
        return review_request_logins(mr, reviewer_key="reviewers", login_key="username")

    def get_pr_author(self, *, pr_url: str) -> str:
        """Return the MR author's GitLab username, or ``""`` when it can't be resolved.

        Fetches the MR payload and reads ``author.username``. Any exception,
        unresolvable project, unparsable URL, or non-dict / author-less
        payload returns ``""`` — the reaction scanners treat an unresolved
        author as "not provably self" and skip the reaction, so a transient
        lookup failure can never cause a reaction on the user's own MR.
        """
        match = _MR_URL_RE.match(urlparse(pr_url).path)
        if match is None:
            return ""
        try:
            project = self._client.resolve_project(match["path"])
            if project is None:
                return ""
            mr = self._client.get_json(f"projects/{project.project_id}/merge_requests/{match['iid']}")
        except Exception:  # noqa: BLE001 — fail safe: an unresolved author must skip the reaction.
            return ""
        if not isinstance(mr, dict):
            return ""
        author = cast("GitLabMergeRequestSummary", mr).get("author")
        if isinstance(author, dict):
            username = author.get("username")
            if isinstance(username, str):
                return username
        return ""

    def assign_reviewer(self, *, pr_url: str, username: str) -> bool:
        """Append *username* as a reviewer on the MR at *pr_url*.

        Resolves the project from the URL path, looks up *username* via the
        GitLab ``/users`` endpoint, then calls
        :meth:`gitlab_api.GitLabAPI.assign_reviewer` which preserves the
        existing reviewer list. Returns ``False`` on any failure (URL
        parse, project lookup, username lookup, PUT failure) so callers
        can surface the failure to the user instead of silently swallowing
        it.
        """
        if not pr_url or not username:
            return False
        match = _MR_URL_RE.match(urlparse(pr_url).path)
        if match is None:
            return False
        try:
            project = self._client.resolve_project(match["path"])
            if project is None:
                return False
            user_id = self._client.resolve_user_id_by_username(username)
            if user_id <= 0:
                return False
            return self._client.assign_reviewer(project.project_id, int(match["iid"]), user_id)
        except Exception:  # noqa: BLE001 — fail closed: callers must see False on lookup errors.
            return False

    def get_issue(self, issue_url: str) -> RawAPIDict:
        """Fetch a GitLab issue from its full URL.

        Propagates :class:`IssueNotFoundError` from the delegate on HTTP 404 (the
        issue was permanently deleted); every other error propagates as-is so the
        scanner keeps retrying it.
        """
        return _issue_ops.get_issue(self._client, issue_url)

    def close_issue(self, *, issue_url: str, reason: IssueCloseReason, comment: str = "") -> RawAPIDict:
        """Close a GitLab issue, optionally leaving an audit-trail note first.

        The note is posted here (not in the delegate) so the delegate stays a
        single-purpose state transition; an unparsable URL still short-circuits
        there, before any write. GitLab records no close reason, so the one asked for is logged.
        """
        logger.info("closing %s as %s; GitLab records no close reason", issue_url, reason.value)
        if comment:
            self.post_issue_comment(issue_url=issue_url, body=comment)
        return _issue_ops.close_issue(self._client, issue_url)

    def update_issue(self, *, issue_url: str, body: str) -> RawAPIDict:
        """Replace a GitLab issue's description in place."""
        return _issue_ops.update_issue(self._client, issue_url, body=body)

    def update_pr_title(self, *, pr_url: str, title: str) -> RawAPIDict:
        return edit_merge_request(self._client, pr_url, {"title": title})

    def update_pr_body(self, *, pr_url: str, body: str) -> RawAPIDict:
        return edit_merge_request(self._client, pr_url, {"description": body})

    def list_issue_related_prs(self, *, issue_url: str) -> list[RawAPIDict]:
        return _issue_relations.related_merge_requests(self._client, issue_url)

    def list_issue_links(self, *, issue_url: str) -> list[RawAPIDict]:
        return _issue_relations.linked_issues(self._client, issue_url)

    def compare_branch(self, *, repo: str, branch: str) -> RawAPIDict:
        return _issue_relations.compare_branch(self._client, repo=repo, branch=branch)

    def edit_issue_labels(self, *, issue_url: str, add: tuple[str, ...], remove: tuple[str, ...]) -> RawAPIDict:
        return _issue_ops.edit_issue_labels(self._client, issue_url, add=add, remove=remove)

    def repo_for_issue_url(self, issue_url: str) -> str:  # noqa: PLR6301 — pure URL parse, on the host for the Protocol surface.
        """Return the project slug that OWNS *issue_url* (the note's own project).

        The evidence command uploads artifacts to this slug so they land in the
        same project's ``/uploads`` namespace the note is created on — a note
        renders only the uploads claimed by its OWN project (a different repo's
        upload 404s). Returns ``""`` for a non-issue URL. See
        :mod:`teatree.backends.gitlab.issue_notes`.
        """
        return _issue_notes.repo_for_issue_url(issue_url)

    def post_issue_comment(self, *, issue_url: str, body: str) -> RawAPIDict:
        """Post a note on a GitLab issue / work item (delegates to :mod:`issue_notes`)."""
        return _issue_notes.post_issue_comment(self._client, issue_url=issue_url, body=body)

    def list_issue_comments(self, *, issue_url: str) -> list[RawAPIDict]:
        """List the notes on a GitLab issue / work item (delegates to :mod:`issue_notes`)."""
        return _issue_notes.list_issue_comments(self._client, issue_url=issue_url)

    def update_issue_comment(self, *, issue_url: str, comment_id: int, body: str) -> RawAPIDict:
        """Edit a note in place to keep ONE evidence note per ticket (delegates to :mod:`issue_notes`)."""
        return _issue_notes.update_issue_comment(self._client, issue_url=issue_url, comment_id=comment_id, body=body)

    def delete_issue_comment(self, *, issue_url: str, comment_id: int) -> RawAPIDict:
        return _issue_notes.delete_issue_comment(self._client, issue_url=issue_url, comment_id=comment_id)

    def get_mr_approvals(self, *, repo: str, pr_iid: int) -> ApprovalState:
        """Return the approval state for an MR — used by ``GitLabApprovalsScanner``.

        ``approvals_left`` is computed from the same ``/merge_requests/<iid>/approvals``
        endpoint that :py:meth:`get_review_state` already consults — the upstream
        ``approvals_left`` field is canonical; falling back to ``required - count``
        when the field is absent. ``unresolved_resolvable`` counts open
        ``resolvable`` discussion threads from ``/merge_requests/<iid>/discussions``
        (system notes and non-resolvable comments are excluded — they cannot block a
        merge under the "must resolve" policy).
        """
        from teatree.backends.gitlab.forge_users import listed_names

        project = self._resolve_project(repo)
        if project is None:
            # MERGE-AUTHORISING read: an unresolvable project must NOT degrade to
            # ``approvals_left=0`` (which reads as "approved, safe to merge").
            # Fail closed — one outstanding approval, no approvers — so an
            # unresolvable slug can never authorise an auto-merge.
            warn_throttled(
                logger,
                f"gitlab-approvals-unresolved:{repo}",
                "GitLab approvals read could not resolve project %r — failing closed (approvals_left=1)",
                repo,
            )
            return ApprovalState(approvals_left=1, approved_by=[], unresolved_resolvable=0)

        raw = self._client.get_mr_approvals(project.project_id, pr_iid)
        approvals_left = _read_int(raw, "approvals_left")
        if approvals_left < 0:
            required = _read_int(raw, "required")
            count = _read_int(raw, "count")
            approvals_left = max(required - count, 0)

        discussions = self._client.get_mr_discussions(project.project_id, pr_iid)
        unresolved_resolvable = _count_unresolved_resolvable_threads(discussions)
        return ApprovalState(
            approvals_left=approvals_left,
            approved_by=listed_names(raw, "approved_by"),
            unresolved_resolvable=unresolved_resolvable,
            count=_read_int(raw, "count"),
            required=_read_int(raw, "required"),
            eligible_approvers=listed_names(raw, "eligible_approvers"),
        )

    def _resolve_project(self, repo: str) -> ProjectInfo | None:
        return _pr_reads.ProjectResolution.resolve_project(self._client, repo)

    def _merge_rpc(self) -> _gitlab_merge_rpc.GitLabApiMergeRpc:
        return _gitlab_merge_rpc.GitLabApiMergeRpc(self._client)

    def fetch_live_head_sha(self, *, slug: str, pr_id: int) -> str:
        return self._merge_rpc().fetch_live_head_sha(slug=slug, pr_id=pr_id)

    def fetch_pr_merge_state(self, *, slug: str, pr_id: int) -> PrMergeState:
        return self._merge_rpc().fetch_pr_merge_state(slug=slug, pr_id=pr_id)

    def fetch_pr_draft_state(self, *, slug: str, pr_id: int) -> DraftState:
        return _pr_reads.DraftReads.state(self._client, self._resolve_project, slug=slug, pr_id=pr_id)

    def fetch_open_pr_url_for_branch(self, *, repo: str, branch: str) -> str | None:
        """The OPEN MR sourced from *branch*: the url, ``""`` for none, ``None`` for unknown."""
        return _pr_reads.mr_url_for_branch(self._client, self._resolve_project, repo=repo, branch=branch)

    def fetch_settled_pr_url_for_branch(self, *, repo: str, branch: str) -> str | None:
        return _pr_reads.mr_url_for_branch(
            self._client, self._resolve_project, repo=repo, branch=branch, states=("merged", "closed")
        )

    def fetch_pr_author(self, *, slug: str, pr_id: int) -> str:
        return self._merge_rpc().fetch_pr_author(slug=slug, pr_id=pr_id)

    def fetch_pr_ownership_facts(self, *, slug: str, pr_id: int) -> RawAPIDict:
        return self._merge_rpc().fetch_pr_ownership_facts(slug=slug, pr_id=pr_id)

    def fetch_pr_last_push(self, *, slug: str, pr_id: int) -> dt.datetime | None:
        return self._merge_rpc().fetch_pr_last_push(slug=slug, pr_id=pr_id)

    def fetch_pr_same_repo(self, *, slug: str, pr_id: int) -> bool | None:
        return self._merge_rpc().fetch_pr_same_repo(slug=slug, pr_id=pr_id)

    def fetch_required_checks_rollup(self, *, slug: str, pr_id: int) -> list[RawAPIDict]:
        return self._merge_rpc().fetch_required_checks_rollup(slug=slug, pr_id=pr_id)

    def fetch_pr_changed_paths(self, *, slug: str, pr_id: int) -> list[str]:
        return self._merge_rpc().fetch_pr_changed_paths(slug=slug, pr_id=pr_id)

    def fetch_pr_content_snapshot(self, *, slug: str, pr_id: int) -> PrContentSnapshot:
        return self._merge_rpc().fetch_pr_content_snapshot(slug=slug, pr_id=pr_id)

    def fetch_pr_carriers(self, *, slug: str, pr_id: int) -> PrCarriers:
        return self._merge_rpc().fetch_pr_carriers(slug=slug, pr_id=pr_id)

    def fetch_pr_message(self, *, slug: str, pr_id: int) -> PrMessage | None:
        return self._merge_rpc().fetch_pr_message(slug=slug, pr_id=pr_id)

    def merge_pr_squash_bound(
        self, *, slug: str, pr_id: int, expected_head_oid: str, message: PrMessage, squash: bool = True
    ) -> ForgeMergeResult:
        return self._merge_rpc().merge_pr_squash_bound(
            slug=slug, pr_id=pr_id, expected_head_oid=expected_head_oid, message=message, squash=squash
        )
