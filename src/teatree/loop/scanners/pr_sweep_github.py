"""GitHub :class:`PrApiClient` for the PR sweep, over the repository's own code host.

The host is the one the loader builds for the repository's URL, so a personal instance reads with the login the
identity ladder picks there. An unreadable head is a :class:`ScannerError`, never a pull request without a head.
"""

from collections.abc import Callable
from dataclasses import dataclass

import httpx

from teatree.core.backend_protocols import HEAD_SHA_UNREADABLE, ApprovalState, CodeHostBackend, approval_granted
from teatree.core.forge_host_factory import code_host_for_url
from teatree.core.intake.forge_payload import author_of, web_url_of
from teatree.core.modelkit.forge_merge_state import MergeConflictState
from teatree.core.overlay_ownership import owns_forge_item
from teatree.core.review.pr_next_action import APPROVED, AWAITING_APPROVAL, UNKNOWN
from teatree.core.self_forge_identities import MergeRequestAuthor
from teatree.loop.scanners.base import classify_http_error
from teatree.loop.scanners.pr_sweep_gitlab import sha_bound_merge
from teatree.loop.scanners.pr_sweep_types import BoundMergeResult, PrSummary
from teatree.types import RawAPIDict, ScannerError, ScannerErrorClass
from teatree.utils.forge import FORGE_HOSTS
from teatree.utils.pr_ref import PrRef
from teatree.utils.run import CommandFailedError

_SCANNER = "pr_sweep"
_FORGE = "github"


@dataclass(frozen=True, slots=True)
class GitHubPrApiClient:
    overlay_name: str = ""

    def list_open_prs(self, *, slug: str) -> list[PrSummary]:
        host = self._host(slug)
        listed = _read(lambda: host.list_prs(repo=slug, state="open"), slug=slug, what="pull request list")
        login = MergeRequestAuthor.our_login(host) if listed else ""
        return [
            _summary(host, slug, item, login) for item in listed if isinstance(item, dict) and owns_forge_item(item)
        ]

    def merge_pr_bound(self, *, slug: str, pr_id: int, expected_head_oid: str) -> BoundMergeResult:  # noqa: PLR6301 — PrApiClient port; the bound merge is the keystone's.
        return sha_bound_merge(PrRef(slug=slug, pr_id=pr_id, host_kind=_FORGE), expected_head_oid=expected_head_oid)

    def update_pr_branch(self, *, slug: str, pr_id: int, expected_head_oid: str) -> bool:  # noqa: PLR6301 — PrApiClient port; no write route updates a GitHub branch.
        _ = (slug, pr_id, expected_head_oid)
        return False

    def _host(self, slug: str) -> CodeHostBackend:
        host = code_host_for_url(f"https://{FORGE_HOSTS[_FORGE]}/{slug}", self.overlay_name)
        if host is None:
            detail = f"no GitHub login can read {slug!r}: no bot token, and the identity ladder picked no person"
            raise ScannerError(scanner=_SCANNER, error_class=ScannerErrorClass.AUTH, detail=detail)
        return host


def queue_hold(pr: PrSummary) -> str:
    """Why the sweep holds the pull request this tick: its own queue entry is unknown or left; else ``""``."""
    from teatree.backends.github import GitHubCodeHost
    from teatree.core.merge.ci_rollup import CodeHostQuery
    from teatree.core.merge.train_scan import factory_join_at

    ref = PrRef(slug=pr.slug, pr_id=pr.number, host_kind=_FORGE)
    if pr.host_kind != _FORGE or factory_join_at(ref, pr.head_sha) is None:
        return ""
    host = CodeHostQuery.for_ref(ref).backend
    if not isinstance(host, GitHubCodeHost):
        return ""
    return host.queue_hold(slug=pr.slug, pr_id=pr.number, head=pr.head_sha, url=pr.url)


def _read[T](call: Callable[[], T], *, slug: str, what: str) -> T:
    try:
        return call()
    except (httpx.HTTPError, CommandFailedError, ValueError) as exc:
        detail = f"GitHub {what} for {slug!r} failed: {type(exc).__name__}"
        error_class = classify_http_error(exc) if isinstance(exc, httpx.HTTPError) else ScannerErrorClass.UNKNOWN
        raise ScannerError(scanner=_SCANNER, error_class=error_class, detail=detail) from exc


def _summary(host: CodeHostBackend, slug: str, item: RawAPIDict, login: str) -> PrSummary:
    number = item.get("number")
    if not isinstance(number, int):
        detail = f"a GitHub pull request of {slug!r} came back with no number"
        raise ScannerError(scanner=_SCANNER, error_class=ScannerErrorClass.UNKNOWN, detail=detail)
    head = host.fetch_live_head_sha(slug=slug, pr_id=number)
    if not head or head == HEAD_SHA_UNREADABLE:
        detail = f"the head of {slug}#{number} could not be read"
        raise ScannerError(scanner=_SCANNER, error_class=ScannerErrorClass.UNKNOWN, detail=detail)
    merge = host.fetch_pr_merge_state(slug=slug, pr_id=number)
    review = _read(lambda: host.get_mr_approvals(repo=slug, pr_iid=number), slug=slug, what="review decision")
    return PrSummary(
        slug=slug,
        number=number,
        head_sha=head,
        is_draft=item.get("draft") is True,
        has_changes_requested=review.get("changes_requested", True),
        url=web_url_of(item),
        title=str(item.get("title") or ""),
        created_at=str(item.get("created_at") or ""),
        updated_at=str(item.get("updated_at") or ""),
        approvals=_approvals(review),
        approval_count=review.get("count"),
        is_conflicted=merge.conflict is MergeConflictState.CONFLICTED,
        author=author_of(item),
        same_repo=host.fetch_pr_same_repo(slug=slug, pr_id=number),
        login=login,
        host_kind=_FORGE,
    )


def _approvals(review: ApprovalState) -> str:
    """Approved, awaiting approval, or unknown when the reviews were not read (no count)."""
    if "count" not in review:
        return UNKNOWN
    return APPROVED if approval_granted(review) else AWAITING_APPROVAL


__all__ = ["GitHubPrApiClient"]
