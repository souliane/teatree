"""The writer's own read of a merge request, and the gates it passes at its live head before a person acts on it."""

import datetime as dt
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast
from urllib.parse import quote

from teatree.backends.gitlab.approval_at_head import Approvals, head_pushed_at
from teatree.backends.gitlab.http_client import parent_ids
from teatree.backends.gitlab.merge_request_approval import not_open_refusal
from teatree.config.repos_row import RepoAction, allows
from teatree.core.models.reviewer_identity import is_non_reviewer_role
from teatree.core.review.gitlab_head_pipeline import select_head_pipeline, with_merged_sources
from teatree.forge_client.gitlab_merge_request import approvers_at, notes, unresolved_threads
from teatree.forge_identity.introspect import api_get
from teatree.forge_writer.owner_request import MERGE_SAFE, OwnerRequest, Receipts, Verb
from teatree.source_activity.actors import username
from teatree.types import RawAPIDict

if TYPE_CHECKING:
    from teatree.forge_writer.github_owner import GitHubLiveMergeRequest

_PAGE = 100


@dataclass(frozen=True, slots=True)
class LiveMergeRequest:
    detail: RawAPIDict
    pipelines: list[RawAPIDict]
    discussions: list[RawAPIDict]
    approvals: RawAPIDict
    versions: list[RawAPIDict]

    @classmethod
    def read(cls, project: str, iid: int, token: str, *, api: str) -> "LiveMergeRequest":
        base = f"projects/{quote(project, safe='')}/merge_requests/{iid}"

        def one(endpoint: str) -> RawAPIDict:
            body = api_get(endpoint, token, api=api).json()
            if not isinstance(body, dict):
                raise TypeError(endpoint)
            return body

        def listed(endpoint: str) -> list[RawAPIDict]:
            items: list[RawAPIDict] = []
            page = 1
            while page:
                response = api_get(f"{endpoint}?per_page={_PAGE}&page={page}", token, api=api)
                body = response.json()
                if not isinstance(body, list) or not all(isinstance(item, dict) for item in body):
                    raise TypeError(endpoint)
                items += body
                page = int(response.headers.get("x-next-page") or 0)
            return items

        def parents_of(sha: str) -> list[str] | None:
            return parent_ids(
                api_get(f"projects/{quote(project, safe='')}/repository/commits/{sha}", token, api=api).json()
            )

        return cls(
            one(base),
            [cast("RawAPIDict", entry) for entry in with_merged_sources(list(listed(f"{base}/pipelines")), parents_of)],
            listed(f"{base}/discussions"),
            one(f"{base}/approvals"),
            listed(f"{base}/versions"),
        )

    @property
    def head(self) -> str:
        return str(self.detail.get("sha") or "")

    @property
    def author(self) -> str:
        return username(self.detail.get("author"))

    def merged_at(self, head: str) -> bool:
        return self.detail.get("state") == "merged" and self.head == head

    def approvers_at_head(self) -> set[str]:
        pushed = self._head_pushed_at()
        return set() if pushed is None else approvers_at(self.approvals, since=pushed, discussions=self.discussions)

    def independent_approvers_at_head(self) -> set[str]:
        """Who approved the head, bar the author and any bot account: the forge's own approval at the head."""
        pushed = self._head_pushed_at()
        recorded = Approvals(self.approvals, notes(self.discussions), author=self.author)
        return set() if pushed is None else recorded.independent_since(pushed, factory_logins=())

    def _head_pushed_at(self) -> dt.datetime | None:
        return head_pushed_at(self.versions, self.head)


@dataclass(frozen=True, slots=True)
class HeadGates:
    """The gates at the live head; the review verdict and the clearance are the ones the writer read itself."""

    live: "LiveMergeRequest | GitHubLiveMergeRequest"
    request: OwnerRequest
    approver: str
    stored: Receipts
    factory_logins: frozenset[str] = frozenset()

    def first_refusal(self) -> str:
        return next((reason for check in self._checks() if (reason := check())), "")

    def _checks(self) -> tuple[Callable[[], str], ...]:
        return (
            self._open,
            self._head,
            self._review,
            self._reviewer,
            self._clearance,
            self._ci,
            self._threads,
            self._author,
            *((self._approved, self._admin_approved) if self.request.verb is Verb.MERGE else ()),
        )

    def _open(self) -> str:
        return not_open_refusal(self.live.detail)

    def _head(self) -> str:
        live, given = self.live.head, self.request.head
        return (
            "" if live == given else f"the live head {live[:8]} is not the head {given[:8]} the gates were recorded at"
        )

    def _review(self) -> str:
        review, head = self.stored.review, self.live.head
        met = review is not None and review.verdict == MERGE_SAFE and review.head == head
        return "" if met else f"there is no merge_safe cold review of {head[:8]} recorded for this merge request"

    def _reviewer(self) -> str:
        review = self.stored.review
        reviewer = review.reviewer if review else ""
        maker = not reviewer or reviewer.casefold() == self.live.author.casefold() or is_non_reviewer_role(reviewer)
        return f"the reviewer {reviewer or 'unnamed'} is the maker of this change" if maker else ""

    def _clearance(self) -> str:
        clear, head = self.stored.clear, self.live.head
        met = clear is not None and clear.live and clear.head == head
        return "" if met else f"there is no live clearance for {head[:8]}"

    def _ci(self) -> str:
        head = select_head_pipeline(
            list(self.live.pipelines), self.request.head, slug=self.request.project, pr_id=self.request.iid
        )
        status = str(head.get("status") or "") if head else ""
        return "" if status == "success" else f"CI at {self.request.head[:8]} is {status or 'absent'}, not green"

    def _threads(self) -> str:
        open_threads = unresolved_threads(self.live.discussions)
        return f"{open_threads} thread(s) are unresolved" if open_threads else ""

    def _author(self) -> str:
        same = self.approver.casefold() == self.live.author.casefold()
        return f"the approving account {self.approver} is the author of the merge request" if same else ""

    def _admin_approved(self) -> str:
        if (
            allows(self.request.project, RepoAction.WRITE_AS_BOT, forge=self.request.forge)
            or self.stored.admin_approval
        ):
            return ""
        return f"no admin approved merging it at {self.request.head[:8]}"

    def _approved(self) -> str:
        bots = self.factory_logins - {self.approver.casefold()}
        met = bool(self.live.approvers_at_head() - {self.live.author.casefold()} - bots)
        head = self.request.head[:8]
        return "" if met else f"the merge request is not approved by an account other than its author at {head}"


@dataclass(frozen=True, slots=True)
class OwnMergeOnOrderGates(HeadGates):
    """A person's own GitHub pull request, merged on their recorded order where the branch rules require no review."""

    def _checks(self) -> tuple[Callable[[], str], ...]:
        return (
            self._open,
            self._head,
            self._review,
            self._reviewer,
            self._clearance,
            self._ci,
            self._threads,
            self._no_review_required,
        )

    def _no_review_required(self) -> str:
        required = cast("GitHubLiveMergeRequest", self.live).required_reviews
        if required is None:
            return f"the branch rules of {self.request.project} could not be read, so no review may be skipped"
        if required:
            return (
                f"the branch rules require {required} approving review(s), and GitHub bars {self.approver} from "
                "approving their own pull request: where the App is installed it opens the pull requests, else a "
                "colleague approves"
            )
        return ""


def github_head_gates(
    live: "GitHubLiveMergeRequest",
    request: OwnerRequest,
    approver: str,
    stored: Receipts,
    factory_logins: frozenset[str],
) -> HeadGates:
    """GitHub bars an author's approval: a person's own pull request merges on their order; any other needs theirs."""
    if request.verb is Verb.MERGE and live.author.casefold() == approver.casefold():
        return OwnMergeOnOrderGates(live, request, approver, stored, factory_logins)
    return HeadGates(live, request, approver, stored, factory_logins)


@dataclass(frozen=True, slots=True)
class ColleagueGates(HeadGates):
    """The gates before the owner approves a colleague's product merge request: no clearance, no thread count."""

    delivering_ticket: int | None = None
    consent: str = ""
    renovate: bool = False
    owner_order: str = ""
    counted_approvers: frozenset[str] = frozenset()

    def _checks(self) -> tuple[Callable[[], str], ...]:
        return (
            self._consented,
            self._open,
            self._head,
            self._review,
            self._reviewer,
            self._ci,
            self._colleague,
            self._author,
        )

    def _consented(self) -> str:
        return "" if self.consent.strip() else "the signed receipt names no recorded owner consent for this approval"

    def _colleague(self) -> str:
        author = self._named_author()
        if not author:
            return "the live merge request names no author, so the author cannot be told from a colleague"
        if not self.factory_logins:
            return "the factory's own forge logins are not declared, so the author cannot be told from a colleague"
        if author in self.factory_logins:
            return f"the author {author} is a factory account, not a colleague"
        if author == self.approver.casefold():
            return f"the author {author} is the owner pool account, not a colleague"
        if self.delivering_ticket is not None:
            return f"the merge request is delivered by factory ticket {self.delivering_ticket}, not by a colleague"
        return ""

    def _named_author(self) -> str:
        """The author's login, only when the live detail names it as a non-blank username string."""
        author = self.live.detail.get("author")
        login = author.get("username") if isinstance(author, dict) else None
        return login.strip().casefold() if isinstance(login, str) else ""


@dataclass(frozen=True, slots=True)
class FactoryColleagueGates(ColleagueGates):
    """The owner's approval of a person's factory merge request: the colleague gates, plus the clearance and threads."""

    def _checks(self) -> tuple[Callable[[], str], ...]:
        return (
            self._consented,
            self._open,
            self._head,
            self._review,
            self._reviewer,
            self._clearance,
            self._ci,
            self._threads,
            self._colleague,
            self._author,
        )


@dataclass(frozen=True, slots=True)
class OrderedApproveGates(ColleagueGates):
    """The owner approves a product merge request they ordered approved, or a Renovate one the factory reviewed."""

    def _checks(self) -> tuple[Callable[[], str], ...]:
        return (self._open, self._head, self._review, self._reviewer, self._ci, self._author)


@dataclass(frozen=True, slots=True)
class ProductMergeGates(ColleagueGates):
    """A product merge as the owner: a colleague approved the head, or their recorded order stands in for one.

    A Renovate merge request needs the clean review of its head the receipt carries, and no colleague.
    """

    def _checks(self) -> tuple[Callable[[], str], ...]:
        reviewed = (self._review, self._reviewer) if self.renovate else ()
        return (self._open, self._head, *reviewed, self._ci, self._threads, self._ours, self._colleague_approved)

    def _ours(self) -> str:
        author = self._named_author()
        if not author:
            return "the live merge request names no author, so it cannot be told whose it is"
        ours = author in self.factory_logins or author == self.approver.casefold()
        return "" if ours or self.renovate else f"the author {author} merges their own merge request"

    def _colleague_approved(self) -> str:
        left = self.live.approvals.get("approvals_left")
        if left != 0:
            return f"the approval rules still require {left} approval(s) at {self.request.head[:8]}"
        if self.renovate or self.owner_order.strip() or self._counted_at_head():
            return ""
        return f"no colleague approved the merge request at {self.request.head[:8]}"

    def _counted_at_head(self) -> set[str]:
        """The approvers of the live head the worker also counted at it: both reads must agree on each one."""
        approved = cast("LiveMergeRequest", self.live).independent_approvers_at_head() & self.counted_approvers
        return approved - self.factory_logins - {self.approver.casefold()}
