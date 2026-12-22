"""The GitHub code host over the REST and GraphQL APIs; every write goes through the one write entry."""

import datetime as dt
from collections.abc import Iterable
from typing import cast
from urllib.parse import quote, quote_plus

from teatree.backends.github import branch_reads, issue_relations, pictures, pr_reads, review_threads
from teatree.backends.github.api import SearchListing, api_get, api_get_paginated, api_succeeds, api_write
from teatree.backends.github.approval_at_head import read_forge_head
from teatree.backends.github.call_failure import is_not_found
from teatree.backends.github.issue_refs import parse_issue_ref
from teatree.backends.github.merge_reads import GitHubMergeReads
from teatree.backends.github.payloads import latest_review_state_from_reviews, reviewer_is_requested
from teatree.backends.github.pr_content import GitHubPrContentReader
from teatree.backends.github.pr_create import create_pr
from teatree.backends.github.pr_notes import GitHubPrNotes
from teatree.backends.github.projects import ranked_on_board
from teatree.backends.github.reads import (
    get_issue,
    list_issue_comments,
    list_pr_comments,
    list_pr_commits,
    list_pr_reviews,
    list_prs,
    list_repo_open_issues,
)
from teatree.backends.github.repository_audience import RepositoryAudience
from teatree.backends.github.repository_hooks import ensure_repository_hook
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
from teatree.core.intake.queue_order import ProjectBoard
from teatree.core.publishing.forge_head import ForgeHead
from teatree.hooks.commit_objects import NOREPLY_DOMAIN
from teatree.types import ForgeListing, RawAPIDict
from teatree.utils import git
from teatree.utils.run import CommandFailedError

#: Intake's queue order: an unsorted search ranks by a relevance score nobody set.
_OLDEST_FIRST = "sort=created&order=asc"


def _object(data: object) -> RawAPIDict:
    return cast("RawAPIDict", data) if isinstance(data, dict) else {}


def _not_an_issue(issue_url: str) -> RawAPIDict:
    return {"error": f"Not a GitHub issue URL: {issue_url}"}


# ast-grep-ignore: ac-django-no-complexity-suppressions
class GitHubCodeHost:  # noqa: PLR0904 — method count reflects the CodeHostBackend Protocol surface, not poor encapsulation.
    forge: str = "github"

    def __init__(self, *, token: str = "", board: ProjectBoard | None = None) -> None:
        self._token = token
        self._board = board
        self._notes = GitHubPrNotes(token)
        self._merge = GitHubMergeReads(token)

    def _search(self, terms: str, *, order: str = "") -> list[RawAPIDict]:
        return self._search_listing(terms, order=order).rows

    def _search_listing(self, terms: str, *, order: str = "") -> ForgeListing:
        query = f"search/issues?q={quote_plus(terms)}&per_page=100" + (f"&{order}" if order else "")
        return SearchListing.read(query, token=self._token)

    def _write(self, endpoint: str, payload: RawAPIDict, *, method: str) -> RawAPIDict:
        return _object(api_write(endpoint, payload, method=method, token=self._token))

    def create_pr(self, spec: PullRequestSpec) -> RawAPIDict:
        return create_pr(spec, token=self._token)

    def ensure_repository_hook(self, repo: str, *, url: str, secret: str, dry_run: bool = False) -> str:
        return ensure_repository_hook(repo, url=url, secret=secret, token=self._token, dry_run=dry_run)

    def current_user(self) -> str:
        return str(_object(api_get("user", token=self._token)).get("login") or "")

    def signed_in_account(self) -> ForgeAccount:
        user = _object(api_get("user", token=self._token))
        login = str(user.get("login") or "")
        # The no-reply address publishes no mailbox, and a push to a public repository takes no other.
        address = f"{user.get('id')}+{login}@{NOREPLY_DOMAIN}" if login and user.get("id") else ""
        return ForgeAccount(login, str(user.get("name") or login), address)

    def is_assignable(self, *, repo: str, login: str) -> bool:
        """204 for an assignable login, 404 otherwise; a failed read is not assignable, so the PR opens unassigned."""
        slug = git.remote_slug(repo=repo)
        return bool(slug and login) and api_succeeds(f"repos/{slug}/assignees/{login}", token=self._token)

    def intake_request_listing(self, *, author: str, merged: bool) -> ForgeListing:
        return self._authored_requests(author, merged=merged)

    def _authored_requests(self, author: str, *, merged: bool, updated_after: str | None = None) -> ForgeListing:
        state = "merged" if merged else "open"
        return self._search_listing(
            f"is:pr is:{state} author:{author}" + (f" updated:>={updated_after}" if updated_after else "")
        )

    def list_my_prs(self, *, author: str, updated_after: str | None = None, enrich: bool = True) -> list[RawAPIDict]:
        """Open PRs by *author*; a search hit carries no CI state, so each is enriched unless *enrich* is off."""
        hits = self._authored_requests(author, merged=False, updated_after=updated_after).rows
        return [pr_reads.enrich_pr_pipeline(hit, token=self._token) for hit in hits] if enrich else hits

    def list_my_merged_prs(self, *, author: str, updated_after: str | None = None) -> list[RawAPIDict]:
        """Search serves at most 1000 hits, so a caller that needs completeness passes a recent *updated_after*."""
        return self._authored_requests(author, merged=True, updated_after=updated_after).rows

    def list_review_requested_prs(self, *, reviewer: str, updated_after: str | None = None) -> list[RawAPIDict]:
        terms = f"is:pr is:open review-requested:{reviewer}"
        return self._search(terms + (f" updated:>={updated_after}" if updated_after else ""))

    def list_prs(self, *, repo: str, state: str = "", author: str = "") -> list[RawAPIDict]:
        return list_prs(repo=repo, state=state, author=author, token=self._token)

    def list_merged_prs_since(self, *, repo: str, since: str) -> list[RawAPIDict]:
        """Every failure re-raises: an empty answer reads as "the factory shipped nothing"."""
        return self._search(f"repo:{repo} is:pr is:merged merged:>={since}")

    def list_unshipped_branches(self, *, repo: str, prefix: str) -> list[str]:
        return branch_reads.list_unshipped_branches(repo=repo, prefix=prefix, token=self._token)

    def get_pr_diff(self, *, repo: str, pr_iid: int) -> list[RawAPIDict]:
        """``[]`` only for a 404; any other failure re-raises, so an unread diff never reads as an empty PR."""
        try:
            return api_get_paginated(f"repos/{repo}/pulls/{pr_iid}/files?per_page=100", token=self._token, strict=True)
        except CommandFailedError as exc:
            if is_not_found(exc):
                return []
            raise

    def get_pr_file_diffs(self, *, repo: str, pr_iid: int) -> dict[str, str | None]:
        return self._notes.file_diffs(repo=repo, pr_iid=pr_iid)

    def list_pr_reviews(self, *, repo: str, pr_iid: int) -> list[RawAPIDict]:
        return list_pr_reviews(repo=repo, pr_iid=pr_iid, token=self._token)

    def list_pr_commits(self, *, repo: str, pr_iid: int) -> list[RawAPIDict]:
        return list_pr_commits(repo=repo, pr_iid=pr_iid, token=self._token)

    def get_repo(self, *, repo: str) -> RawAPIDict:
        """``{"error": ...}`` for an unknown repository, never an uncaught transport failure."""
        try:
            data = api_get(f"repos/{repo}", token=self._token)
        except CommandFailedError:
            return {"error": f"Could not resolve repo: {repo}"}
        return _object(data) or {"error": f"Repo not found: {repo}"}

    def may_write_repository(self, *, repo: str, login: str) -> bool:
        """Whether *login* may push to *repo*; a failed read raises."""
        if not login:
            return False
        endpoint = f"repos/{repo}/collaborators/{quote(login, safe='')}/permission"
        return _object(api_get(endpoint, token=self._token)).get("permission") in {"admin", "write"}

    def repository_audience(self, repo: str) -> RepositoryAudience:
        return RepositoryAudience.read(repo, token=self._token)

    def post_pr_comment(self, *, repo: str, pr_iid: int, body: str) -> RawAPIDict:
        return self._notes.post_comment(repo=repo, pr_iid=pr_iid, body=body)

    def update_pr_comment(self, *, repo: str, pr_iid: int, comment_id: int, body: str) -> RawAPIDict:
        _ = pr_iid  # GitHub comment ids are unique across the repository
        return self._notes.update_comment(repo=repo, comment_id=comment_id, body=body)

    def list_pr_comments(self, *, repo: str, pr_iid: int) -> list[RawAPIDict]:
        return list_pr_comments(repo=repo, pr_iid=pr_iid, token=self._token)

    def list_pr_review_activity(self, *, repo: str, pr_iid: int) -> list[RawAPIDict]:
        endpoints = (f"issues/{pr_iid}/comments", f"pulls/{pr_iid}/comments", f"pulls/{pr_iid}/reviews")
        return [
            entry
            for endpoint in endpoints
            for entry in api_get_paginated(f"repos/{repo}/{endpoint}?per_page=100", token=self._token, strict=True)
        ]

    def get_pr_engaged_reviewers(self, *, repo: str, pr_iid: int) -> list[str]:
        pr = api_get(f"repos/{repo}/pulls/{pr_iid}", token=self._token)
        requested = pr_reads.ReviewerReads.requested(pr, repo=repo, pr_iid=pr_iid)
        return pr_reads.ReviewerReads.engaged(requested, self.list_pr_reviews(repo=repo, pr_iid=pr_iid))

    def find_pr_review(self, *, repo: str, pr_iid: int, marker: str) -> bool:
        return self._notes.find_review(repo=repo, pr_iid=pr_iid, marker=marker)

    def submit_pr_review(self, *, repo: str, pr_iid: int, review: PrReview) -> RawAPIDict:
        return self._notes.submit_review(repo=repo, pr_iid=pr_iid, review=review)

    def list_review_threads(self, *, repo: str, pr_iid: int) -> list[RawAPIDict]:
        return review_threads.list_review_threads(repo=repo, pr_iid=pr_iid, token=self._token)

    def resolve_review_thread(self, *, repo: str, pr_iid: int, thread_id: str) -> RawAPIDict:
        _ = (repo, pr_iid)
        return self._notes.resolve_thread(thread_id=thread_id)

    def list_pr_discussions(self, *, repo: str, pr_iid: int) -> list[RawAPIDict]:
        return self._notes.list_discussions(repo=repo, pr_iid=pr_iid)

    def list_assigned_issues(self, *, assignee: str, repo_slugs: tuple[str, ...] = ()) -> list[RawAPIDict]:
        issues = self._search(f"is:issue is:open assignee:{assignee}" + "".join(f" repo:{s}" for s in repo_slugs))
        return ranked_on_board(issues, self._board, token=self._token) if self._board else issues

    def list_my_assigned_issues(self) -> list[RawAPIDict]:
        issues = self._search("is:issue is:open assignee:@me")
        return ranked_on_board(issues, self._board, token=self._token) if self._board else issues

    def list_authored_issues(self, *, author: str, repo_slugs: tuple[str, ...] = ()) -> list[RawAPIDict]:
        terms = f"is:issue is:open author:{author}" + "".join(f" repo:{s}" for s in repo_slugs)
        return self._search(terms, order=_OLDEST_FIRST)

    def list_labeled_issues(self, *, label: str, repo_slugs: tuple[str, ...] = ()) -> list[RawAPIDict]:
        terms = f'is:issue is:open label:"{label}"' + "".join(f" repo:{s}" for s in repo_slugs)
        return self._search(terms, order=_OLDEST_FIRST)

    def create_issue(self, *, repo: str, title: str, body: str, labels: list[str] | None = None) -> RawAPIDict:
        payload: RawAPIDict = {"title": title, "body": body, **({"labels": labels} if labels else {})}
        return self._write(f"repos/{repo}/issues", payload, method="POST")

    @staticmethod
    def create_issue_resolving_threads(spec: "IssueResolutionSpec") -> RawAPIDict:
        _ = spec
        return {"error": "GitHub cannot resolve review threads through issue creation"}

    def create_sub_issue(
        self, *, parent_url: str, title: str, body: str, labels: list[str] | None = None, child_type: str = "Task"
    ) -> RawAPIDict:
        _ = (title, body, labels, self._token)
        return {"error": f"GitHub child work items are not supported (parent={parent_url}, type={child_type})"}

    def search_open_issues(self, *, repo: str, query: str) -> list[RawAPIDict]:
        return self._search(f"repo:{repo} is:issue is:open {query}")

    def list_repo_open_issues(self, *, repo: str) -> list[RawAPIDict]:
        return list_repo_open_issues(repo=repo, token=self._token)

    def close_issue(self, *, issue_url: str, reason: IssueCloseReason, comment: str = "") -> RawAPIDict:
        if (ref := parse_issue_ref(issue_url)) is None:
            return _not_an_issue(issue_url)
        if comment:
            self.post_issue_comment(issue_url=issue_url, body=comment)
        return self._write(
            f"repos/{ref[0]}/issues/{ref[1]}", {"state": "closed", "state_reason": reason.value}, method="PATCH"
        )

    def update_pr_title(self, *, pr_url: str, title: str) -> RawAPIDict:
        return self._patch_pr(pr_url, {"title": title})

    def update_pr_body(self, *, pr_url: str, body: str) -> RawAPIDict:
        return self._patch_pr(pr_url, {"body": body})

    def _patch_pr(self, pr_url: str, fields: RawAPIDict) -> RawAPIDict:
        if (ref := pr_reads.pr_ref(pr_url)) is None:
            return {"error": f"Not a GitHub pull request URL: {pr_url}"}
        return self._write(f"repos/{ref[0]}/issues/{ref[1]}", fields, method="PATCH")

    def update_issue(self, *, issue_url: str, body: str) -> RawAPIDict:
        if (ref := parse_issue_ref(issue_url)) is None:
            return _not_an_issue(issue_url)
        return self._write(f"repos/{ref[0]}/issues/{ref[1]}", {"body": body}, method="PATCH")

    def edit_issue_labels(self, *, issue_url: str, add: tuple[str, ...], remove: tuple[str, ...]) -> RawAPIDict:
        if (ref := parse_issue_ref(issue_url)) is None:
            return _not_an_issue(issue_url)
        endpoint = f"repos/{ref[0]}/issues/{ref[1]}/labels"
        data = api_write(endpoint, {"labels": list(add)}, method="POST", token=self._token) if add else None
        for label in remove:
            data = api_write(f"{endpoint}/{quote(label, safe='')}", {}, method="DELETE", token=self._token)
        if isinstance(data, dict):
            return cast("RawAPIDict", data)
        return {"labels": data} if isinstance(data, list) else {"error": "GitHub issue labels were not returned"}

    def upload_file(self, *, repo: str, filepath: str, head: PullRequestHead | None = None) -> RawAPIDict:
        _ = repo  # the comment's project; the picture is a file of the pull request's
        return pictures.committed_picture(filepath, head=head, token=self._token)

    def verify_upload(self, *, repo: str, upload: RawAPIDict) -> UploadVerification:
        return pictures.read_back(repo, upload, token=self._token)

    def get_issue(self, issue_url: str) -> RawAPIDict:
        return get_issue(issue_url=issue_url, token=self._token)

    def repo_for_issue_url(self, issue_url: str) -> str:  # noqa: PLR6301 — pure URL parse, on the host for the Protocol surface.
        ref = parse_issue_ref(issue_url)
        return ref[0] if ref is not None else ""

    def post_issue_comment(self, *, issue_url: str, body: str) -> RawAPIDict:
        if (ref := parse_issue_ref(issue_url)) is None:
            return _not_an_issue(issue_url)
        return self._write(f"repos/{ref[0]}/issues/{ref[1]}/comments", {"body": body}, method="POST")

    def list_issue_comments(self, *, issue_url: str) -> list[RawAPIDict]:
        return list_issue_comments(issue_url=issue_url, token=self._token)

    def list_issue_related_prs(self, *, issue_url: str) -> list[RawAPIDict]:
        return issue_relations.related_pull_requests(issue_url, token=self._token)

    def list_issue_links(self, *, issue_url: str) -> list[RawAPIDict]:
        return issue_relations.linked_issues(issue_url, token=self._token)

    def compare_branch(self, *, repo: str, branch: str) -> RawAPIDict:
        return issue_relations.compare_branch(repo=repo, branch=branch, token=self._token)

    def update_issue_comment(self, *, issue_url: str, comment_id: int, body: str) -> RawAPIDict:
        if (ref := parse_issue_ref(issue_url)) is None:
            return _not_an_issue(issue_url)
        return self._write(f"repos/{ref[0]}/issues/comments/{comment_id}", {"body": body}, method="PATCH")

    def delete_issue_comment(self, *, issue_url: str, comment_id: int) -> RawAPIDict:
        if (ref := parse_issue_ref(issue_url)) is None:
            return _not_an_issue(issue_url)
        self._write(f"repos/{ref[0]}/issues/comments/{comment_id}", {}, method="DELETE")
        return {}

    def get_mr_approvals(self, *, repo: str, pr_iid: int) -> ApprovalState:
        return pr_reads.approval_state(repo=repo, pr_iid=pr_iid, token=self._token)

    def get_review_state(self, *, pr_url: str, reviewer: str) -> ReviewState:
        """The reviewer's latest standing review; still requested after a dismissal is ``PENDING``; else ``NONE``."""
        if (ref := pr_reads.pr_ref(pr_url)) is None or not reviewer:
            return ReviewState.NONE
        base = f"repos/{ref[0]}/pulls/{ref[1]}"
        reviews = api_get_paginated(f"{base}/reviews?per_page=100", token=self._token)
        if (terminal := latest_review_state_from_reviews(reviews, reviewer)) is not None:
            return terminal
        return (
            ReviewState.PENDING
            if reviewer_is_requested(api_get(base, token=self._token), reviewer)
            else ReviewState.NONE
        )

    def get_pr_open_state(self, *, pr_url: str) -> PrOpenState:
        return pr_reads.pr_open_state(pr_url=pr_url, token=self._token)

    def get_pr_review_request_logins(self, *, pr_url: str, by_hand: bool = False) -> tuple[str, ...] | None:
        """Requested reviewers, assignees and review authors: GitHub drops a reviewer from the request on review."""
        if (ref := pr_reads.pr_ref(pr_url)) is None:
            return None
        base = f"repos/{ref[0]}/pulls/{ref[1]}"
        pr = api_get(base, token=self._token)
        if (requested := review_request_logins(pr, reviewer_key="requested_reviewers", login_key="login")) is None:
            return None
        try:
            reviews = api_get_paginated(f"{base}/reviews?per_page=100", token=self._token, strict=True)
            return tuple(pr_reads.ReviewerReads.engaged(requested, reviews, by_hand=by_hand))
        except (CommandFailedError, TypeError, ValueError):
            return None

    def get_pr_author(self, *, pr_url: str) -> str:
        return pr_reads.pr_author(pr_url=pr_url, token=self._token)

    def fetch_open_pr_url_for_branch(self, *, repo: str, branch: str) -> str | None:
        return pr_reads.pr_url_for_branch(repo=repo, branch=branch, token=self._token)

    def fetch_settled_pr_url_for_branch(self, *, repo: str, branch: str) -> str | None:
        return pr_reads.pr_url_for_branch(repo=repo, branch=branch, token=self._token, state="closed")

    def read_forge_head(
        self, *, slug: str, pr_id: int, factory_logins: Iterable[str], own_logins: set[str]
    ) -> ForgeHead:
        return read_forge_head(slug, pr_id, token=self._token, factory_logins=factory_logins, own_logins=own_logins)

    def fetch_live_head_sha(self, *, slug: str, pr_id: int) -> str:
        return self._merge.fetch_live_head_sha(slug=slug, pr_id=pr_id)

    def fetch_pr_content_snapshot(self, *, slug: str, pr_id: int) -> PrContentSnapshot:
        return GitHubPrContentReader(self._token).snapshot(slug=slug, pr_id=pr_id)

    def fetch_pr_carriers(self, *, slug: str, pr_id: int) -> PrCarriers:
        return self._merge.fetch_pr_carriers(slug=slug, pr_id=pr_id)

    def fetch_pr_merge_state(self, *, slug: str, pr_id: int) -> PrMergeState:
        return self._merge.fetch_pr_merge_state(slug=slug, pr_id=pr_id)

    def fetch_pr_draft_state(self, *, slug: str, pr_id: int) -> DraftState:
        return self._merge.fetch_pr_draft_state(slug=slug, pr_id=pr_id)

    def fetch_pr_author(self, *, slug: str, pr_id: int) -> str:
        return self._merge.fetch_pr_author(slug=slug, pr_id=pr_id)

    def fetch_pr_ownership_facts(self, *, slug: str, pr_id: int) -> RawAPIDict:
        return self._merge.fetch_pr_ownership_facts(slug=slug, pr_id=pr_id)

    @staticmethod
    def fetch_pr_last_push(*, slug: str, pr_id: int) -> dt.datetime | None:
        """No push time is read on GitHub: ``None``, which a personal instance's pickup window reads as unread."""
        del slug, pr_id
        return None

    def fetch_pr_same_repo(self, *, slug: str, pr_id: int) -> bool | None:
        return self._merge.fetch_pr_same_repo(slug=slug, pr_id=pr_id)

    def fetch_required_checks_rollup(self, *, slug: str, pr_id: int) -> list[RawAPIDict]:
        return self._merge.fetch_required_checks_rollup(slug=slug, pr_id=pr_id)

    def fetch_pr_changed_paths(self, *, slug: str, pr_id: int) -> list[str]:
        return self._merge.fetch_pr_changed_paths(slug=slug, pr_id=pr_id)

    def fetch_pr_message(self, *, slug: str, pr_id: int) -> PrMessage | None:
        return self._merge.fetch_pr_message(slug=slug, pr_id=pr_id)

    def merge_pr_squash_bound(
        self, *, slug: str, pr_id: int, expected_head_oid: str, message: PrMessage, squash: bool = True
    ) -> ForgeMergeResult:
        return self._merge.merge_pr_squash_bound(
            slug=slug, pr_id=pr_id, expected_head_oid=expected_head_oid, message=message, squash=squash
        )

    def queue_hold(self, *, slug: str, pr_id: int, head: str, url: str) -> str:
        return self._merge.queue_hold(slug=slug, pr_id=pr_id, head=head, url=url)
