from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, cast

from teatree.core.modelkit.gate_registry import get_resolver
from teatree.core.modelkit.gate_verdict import ReadOutcome, guarded_read
from teatree.core.modelkit.git_observations import head_at
from teatree.core.models.ticket_checkouts import open_merge_requests, ticket_worktrees
from teatree.core.models.ticket_e2e_heads import in_scope_worktrees, scoped_review
from teatree.utils import git
from teatree.utils.git_remote import host_from_remote, slug_from_remote
from teatree.utils.git_remote_ops import configured_remote_url
from teatree.utils.git_replay import asked
from teatree.utils.gitlab_project_path import declared_project_path
from teatree.utils.url_slug import pr_ref_from_url

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from teatree.core.modelkit.e2e_lane import SpecLeg
    from teatree.core.models.e2e_gate_inputs import GateInputs
    from teatree.core.models.e2e_task_target import E2eTaskTarget
    from teatree.core.models.pull_request import PullRequest
    from teatree.core.models.ticket import Ticket
    from teatree.core.models.worktree import Worktree
    from teatree.utils.pr_ref import PrRef


@dataclass(frozen=True, slots=True)
class PublishedE2eDiff:
    head: str
    branch: str
    paths: tuple[str, ...]
    deleted: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class OwedE2e:
    request_id: int
    inputs: "GateInputs | None" = None
    checkout: "Worktree | None" = None
    repair_reason: str = ""


@dataclass(frozen=True, slots=True)
class E2eCheckoutInputs:
    checkouts: "tuple[GateInputs, ...]"

    @property
    def frontend(self) -> bool:
        return any(inputs.frontend for inputs in self.checkouts)

    @property
    def missing_spec(self) -> bool:
        return any(inputs.lacks_a_spec for inputs in self.checkouts)

    @property
    def unread_requirements(self) -> str:
        return "; ".join(dict.fromkeys(reason for inputs in self.checkouts if (reason := inputs.unread_requirements)))

    @property
    def required_legs(self) -> "tuple[SpecLeg, ...]":
        return tuple(dict.fromkeys(leg for inputs in self.checkouts for leg in inputs.required_legs))

    @property
    def required_specs(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(leg.spec for leg in self.required_legs))

    @property
    def requires_evidence(self) -> bool:
        return any(inputs.requires_evidence for inputs in self.checkouts)

    @property
    def assessed_reason(self) -> str:
        if self.requires_evidence:
            return ""
        return "; ".join(dict.fromkeys(filter(None, (inputs.assessed_reason for inputs in self.checkouts))))

    def legs_context(self) -> str:
        return "\n\n".join(context for inputs in self.checkouts if (context := inputs.legs_context()))

    def evidence_serves_at(self, head: str) -> bool:
        return any(inputs.head_sha == head and inputs.evidence_serves() for inputs in self.checkouts)


def checkouts_for_e2e_target(
    worktrees: "Iterable[Worktree]", target: "E2eTaskTarget"
) -> "tuple[tuple[Worktree, str], ...]":
    candidates = [
        (worktree, head_at(path))
        for worktree in worktrees
        if (not target.checkout_id or worktree.pk == target.checkout_id)
        and (path := worktree.checkout_path)
        and Path(path).is_dir()
    ]
    exact = tuple((worktree, head) for worktree, head in candidates if target.names_head(head))
    related = exact or tuple(
        (worktree, head)
        for worktree, head in candidates
        if head and git.check(repo=worktree.checkout_path, args=["merge-base", "--is-ancestor", target.head, head])
    )
    return related if len(related) == 1 else ()


def read_published_e2e_diff(url: str) -> ReadOutcome[PublishedE2eDiff | None]:
    reader = cast("Callable[[str], PublishedE2eDiff | None]", get_resolver("published_e2e_diff"))
    return asked(
        ("published e2e request", (url,), ""),
        lambda: guarded_read(f"the published E2E diff of {url}", partial(reader, url), neutral=None),
    )


def published_request_at(
    ticket: "Ticket", head: str, *, request_id: int = 0, repo_slug: str = ""
) -> "tuple[PullRequest, PublishedE2eDiff] | None":
    requests = open_merge_requests(ticket)
    if request_id:
        requests = requests.filter(pk=request_id)
    slug = declared_project_path(repo_slug)
    matches: list[tuple[PullRequest, PublishedE2eDiff]] = []
    for request in requests:
        request_slug = ref.slug if (ref := pr_ref_from_url(request.url)) else request.repo
        if slug and declared_project_path(request_slug) != slug:
            continue
        read = read_published_e2e_diff(request.url)
        if read.failed:
            return None
        if read.value is not None and read.value.head == head:
            matches.append((request, read.value))
    return matches[0] if len(matches) == 1 else None


def _origin_matches(path: str, ref: "PrRef | None") -> bool:
    if ref is None:
        return True
    remote = configured_remote_url(path)
    host = host_from_remote(remote)
    return not host or (
        host == ref.host and declared_project_path(slug_from_remote(remote)) == declared_project_path(ref.slug)
    )


def checkout_for_published_diff(
    worktrees: "Iterable[tuple[Worktree, str]]", request: "PullRequest", published: PublishedE2eDiff
) -> "Worktree | None":
    ref = pr_ref_from_url(request.url)
    slug = ref.slug if ref is not None else request.repo
    matching = [
        worktree
        for worktree, repo in worktrees
        if declared_project_path(repo) == declared_project_path(slug)
        and worktree.branch == published.branch
        and worktree.claims_a_path
        and (path := worktree.checkout_path)
        and Path(path).is_dir()
        and _origin_matches(path, ref)
        and head_at(path) == published.head
        and git.current_branch(repo=path) == published.branch
    ]
    return matching[0] if len(matching) == 1 else None


def _checkout_diff(repo: str, head: str, *, deleted_only: bool = False) -> list[str]:
    if not head:
        msg = f"the checkout head could not be read for {repo}"
        raise FileNotFoundError(msg)
    return git.changed_files(repo=repo, head=head, deleted_only=deleted_only)


def _gate_inputs(
    ticket: "Ticket", slug: str, head: str, paths: "Callable[[], list[str]]", deleted: "Callable[[], list[str]]"
) -> "GateInputs":
    return cast(
        "GateInputs",
        get_resolver("mandatory_e2e_gate_inputs")(
            ticket, read_diff=paths, head_sha=head, read_deleted=deleted, repo_slug=slug
        ),
    )


def inputs_for_checkout(
    ticket: "Ticket", repo: str, slug: str, *, request: "PullRequest | None" = None
) -> "GateInputs":
    head = head_at(repo) if repo and Path(repo).is_dir() else ""
    ref = pr_ref_from_url(request.url) if request is not None else None
    project = ref.slug if ref else slug
    host = ref.host if ref else host_from_remote(configured_remote_url(repo)) if head else ""
    inputs = _gate_inputs(
        ticket,
        project,
        head,
        partial(_checkout_diff, repo, head),
        partial(_checkout_diff, repo, head, deleted_only=True),
    )
    return replace(inputs, request_id=request.pk if request is not None else 0, repo_slug=project, repo_host=host)


def inputs_for_published_diff(ticket: "Ticket", request: "PullRequest", published: PublishedE2eDiff) -> "GateInputs":
    ref = pr_ref_from_url(request.url)
    slug = ref.slug if ref is not None else request.repo
    inputs = _gate_inputs(ticket, slug, published.head, lambda: list(published.paths), lambda: list(published.deleted))
    return replace(inputs, request_id=request.pk, repo_host=ref.host if ref is not None else "")


def inputs_for_attempt(ticket: "Ticket", target: "E2eTaskTarget") -> tuple[tuple[str, ...], E2eCheckoutInputs | None]:
    request = open_merge_requests(ticket).filter(pk=target.request_id).first() if target.request_id else None
    if target.request_id and request is None:
        return (), None
    ref = pr_ref_from_url(request.url) if request is not None else None
    checkouts = checkouts_for_e2e_target(ticket_worktrees(ticket), target)
    checkouts = tuple((worktree, head) for worktree, head in checkouts if _origin_matches(worktree.checkout_path, ref))
    heads = tuple(head for _, head in checkouts)
    review = scoped_review(ticket, at_merge=True)
    if review is None:
        return heads, None
    ids = {worktree.pk for worktree, _ in checkouts}
    observed = tuple(
        inputs_for_checkout(ticket, worktree.checkout_path, slug, request=request)
        for worktree, slug in in_scope_worktrees(ticket, review)
        if worktree.pk in ids
    )
    return heads, E2eCheckoutInputs(observed) if observed else None
