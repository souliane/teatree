"""The repository and commit a pre-open review is about, from its queued task through replay."""

from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple
from urllib.parse import urlsplit

from teatree.core.modelkit.project_repo_identity import checkout_project, project_repo_identity_for_ticket
from teatree.core.models.pull_request import PullRequest
from teatree.core.models.review_verdict import HeadVerdictState, ReviewVerdict
from teatree.core.models.shippable_work import shipping_checkout
from teatree.core.models.ticket_checkouts import CheckoutHeadReader
from teatree.core.models.ticket_evidence import recorded_anti_vacuity_attestation
from teatree.git_sha import is_commit_prefix
from teatree.utils.git_remote import host_from_remote, slug_from_remote
from teatree.utils.git_remote_ops import configured_remote_url
from teatree.utils.pr_ref import project_key
from teatree.utils.url_slug import pr_ref_from_url

if TYPE_CHECKING:
    from teatree.core.models.task import Task
    from teatree.core.models.ticket import Ticket
    from teatree.core.models.worktree import Worktree

GATE_REVIEW_REASON_PREFIX = "Self-review owed before the MR opens"
_DEFAULT_CHECKOUT = "the ticket checkout"
#: From this many live merge requests on, each one is reviewed by its own task.
_PER_REPOSITORY_REVIEWS = 2


def gate_review_reason(head: str, repo: str) -> str:
    """The reason a gate-queued review carries: it names the repo and head, and is what the bound counts."""
    return f"{GATE_REVIEW_REASON_PREFIX}: repo={repo or _DEFAULT_CHECKOUT} head={head}"


def queued_repo(task: "Task | None") -> str:
    reason = task.execution_reason if task else ""
    repo, marker, _ = reason.partition(f"{GATE_REVIEW_REASON_PREFIX}: repo=")[2].partition(" head=")
    return repo if marker and repo != _DEFAULT_CHECKOUT else ""


def matches_review_origin(origin_url: str, ticket_url: str, slug: str) -> bool:
    ticket_host = (urlsplit(ticket_url).hostname or "").lower()
    return bool(
        ticket_host
        and host_from_remote(origin_url) == ticket_host
        and slug_from_remote(origin_url).casefold() == slug.casefold()
    )


def _repository(ticket: "Ticket", repo: str) -> str:
    identity = project_repo_identity_for_ticket(ticket)
    if Path(repo).is_absolute():
        leaf = Path(repo).name
        named = identity.canonical(leaf)
        if named in {identity.canonical(name) for name in identity.listed}:
            return project_key(named)
        return repo
    return project_key(identity.canonical(repo))


def review_checkout(ticket: "Ticket", task: "Task | None", *, repo: str = "") -> "Worktree | None":
    """An explicitly queued repository takes precedence over the default shipping checkout."""
    if not (repo := repo or queued_repo(task)):
        return shipping_checkout(ticket)
    wanted = _repository(ticket, repo)
    projects = {
        _repository(ticket, ref.slug) for pr in PullRequest.objects.open_of(ticket) if (ref := pr_ref_from_url(pr.url))
    }
    direct_pr = pr_ref_from_url(ticket.issue_url)
    direct_project = _repository(ticket, direct_pr.slug) if direct_pr else ""
    if direct_project:
        projects.add(direct_project)
    wanted = checkout_project(wanted, projects)
    matches = []
    for row in ticket.worktrees.filter(part__isnull=True):
        if not row.claims_a_path or not Path(row.checkout_path).is_dir():
            continue
        name = _repository(ticket, row.repo_path)
        if checkout_project(name, projects) == wanted or (
            direct_pr is not None
            and wanted == direct_project
            and name == wanted.rpartition("/")[2]
            and matches_review_origin(configured_remote_url(row.checkout_path), ticket.issue_url, direct_pr.slug)
        ):
            matches.append(row)
    return matches[0] if len(matches) == 1 else None


class ReviewedHead(NamedTuple):
    sha: str = ""
    refusal: str = ""


def head_conflict(ticket: "Ticket", repo: str, head: str, heads: object) -> str:
    if isinstance(heads, dict) and heads:
        wanted = _repository(ticket, repo)
        for named, sha in heads.items():
            if _repository(ticket, str(named)) == wanted and not is_commit_prefix(str(sha), head):
                return f"The per-repository review of {repo} must name the reviewed head ({head})."
    return ""


def _without_review_checkout(ticket: "Ticket", task: "Task", *, recorded: bool) -> ReviewedHead:
    paths = [Path(row.checkout_path) for row in ticket.worktrees.all() if row.claims_a_path]
    # An already recorded review with no checkout left goes to the workspace and forge hold.
    if not queued_repo(task) and (
        not paths or (recorded and ticket.state == ticket.State.TESTED and not any(path.exists() for path in paths))
    ):
        return ReviewedHead()
    return ReviewedHead(refusal="Could not identify the current checkout for this review.")


def pre_open_head(
    ticket: "Ticket", asserted: str, *, task: "Task", heads: object, recorded: bool = False
) -> ReviewedHead:
    """Bind the proof and verdict to the same commit at recording, completion and replay."""
    target = review_checkout(ticket, task)
    if target is None or not target.claims_a_path:
        return _without_review_checkout(ticket, task, recorded=recorded)
    refusal = "Could not identify the current checkout head for this review."
    head, repo = CheckoutHeadReader.read_for_review(target, refusal=refusal)
    if not head:
        return ReviewedHead(refusal=refusal)
    if not is_commit_prefix(asserted, head):
        return ReviewedHead(refusal=f"The review verdict must name the current checkout head ({head}).")
    if conflict := head_conflict(ticket, repo, head, heads):
        return ReviewedHead(refusal=conflict)
    if (
        recorded
        and recorded_anti_vacuity_attestation(ticket)
        and recorded_anti_vacuity_attestation(ticket, head).get("head_sha") != head
    ):
        return ReviewedHead(refusal=f"The maker's proof must cover the current checkout head ({head}).")
    return ReviewedHead(sha=head)


def review_pull_requests(ticket: "Ticket", task: "Task | None") -> list[PullRequest]:
    live = PullRequest.objects.open_of(ticket)
    if ticket.role != ticket.Role.AUTHOR or not (repo := queued_repo(task)):
        return list(live[:2])
    wanted = _repository(ticket, repo)
    matches = []
    for row in live:
        if not (ref := pr_ref_from_url(row.url)):
            matches.append(row)
            continue
        project = _repository(ticket, ref.slug)
        if checkout_project(wanted, {project}) == project:
            matches.append(row)
    return matches


class MergeRequestReview(NamedTuple):
    head: str
    repo: str

    @property
    def reason(self) -> str:
        return gate_review_reason(self.head, self.repo)


def _merge_request_reviews(ticket: "Ticket") -> list[tuple[MergeRequestReview, bool]]:
    """Each live merge request of an author ticket with several, and whether it has a merge_safe verdict at its head."""
    if ticket.role != ticket.Role.AUTHOR:
        return []
    live = list(PullRequest.objects.open_of(ticket).order_by("pk"))
    if len(live) < _PER_REPOSITORY_REVIEWS:
        return []
    reviews = []
    for ref in (ref for row in live if (ref := pr_ref_from_url(row.url))):
        head, _ = CheckoutHeadReader.read(review_checkout(ticket, None, repo=ref.slug))
        state = (
            ReviewVerdict.objects.effective_state_at(slug=ref.slug, pr_id=ref.pr_id, head_sha=head) if head else None
        )
        reviews.append((MergeRequestReview(head, ref.slug), state is HeadVerdictState.MERGE_SAFE))
    return reviews


def pull_request_owing_review(ticket: "Ticket") -> MergeRequestReview | None:
    return next((review for review, passed in _merge_request_reviews(ticket) if not passed), None)


def pull_request_to_review(ticket: "Ticket") -> MergeRequestReview | None:
    """The merge request a new review takes: the first one still owed, else the first, so no review is unbound."""
    reviews = _merge_request_reviews(ticket)
    first = reviews[0][0] if reviews else None
    return next((review for review, passed in reviews if not passed), first)
