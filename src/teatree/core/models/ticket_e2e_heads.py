"""Which checkouts of a ticket its e2e run judges, and the heads a run or a person's bypass counts at."""

from typing import TYPE_CHECKING, Protocol, cast

from django.apps import apps

from teatree.core.modelkit.gate_registry import get_resolver
from teatree.core.modelkit.project_repo_identity import ProjectRepoIdentity
from teatree.core.models.shippable_work import worktree_carrying_the_change
from teatree.core.models.ticket_checkouts import (
    checkout_heads,
    heads_of,
    on_disk,
    open_merge_requests,
    ticket_worktrees,
)
from teatree.core.models.ticket_worktree_checks import mr_worktree_path
from teatree.git_sha import is_commit_prefix
from teatree.utils.gitlab_project_path import declared_project_path

if TYPE_CHECKING:
    from teatree.core.models.e2e_bypass import E2EBypassApproval
    from teatree.core.models.ticket import Ticket
    from teatree.core.models.worktree import Worktree


class _ReviewRepositories(Protocol):
    def repo_project_paths(self) -> dict[str, str]: ...


def scoped_review(ticket: "Ticket", *, at_merge: bool = False) -> "_ReviewRepositories | None":
    """The review facet of the ticket's overlay when it declares a mandatory-E2E repo scope."""
    return cast("_ReviewRepositories | None", get_resolver("mandatory_e2e_review")(ticket, at_merge=at_merge))


def in_scope_worktrees(
    ticket: "Ticket",
    review: _ReviewRepositories,
    *,
    at_merge: bool = False,
    worktrees: "list[Worktree] | None" = None,
) -> list[tuple["Worktree", str]]:
    """Each checkout the merge judges e2e on, with its repository: the merge's own rule leaves none of them outside."""
    open_repos = tuple(open_merge_requests(ticket).values_list("repo", flat=True)) if at_merge else ()
    identity = ProjectRepoIdentity(review.repo_project_paths(), listed=open_repos)
    opened = {declared_project_path(identity.declared(repo)) for repo in open_repos} - {""}
    slugs = (
        (worktree, identity.declared_project(worktree.repo_path) or identity.canonical(worktree.repo_path))
        for worktree in (ticket_worktrees(ticket) if worktrees is None else worktrees)
    )
    return [
        (worktree, slug)
        for worktree, slug in slugs
        if (not open_repos or (not slug.startswith("/") and declared_project_path(slug) in opened))
        and not repo_outside_e2e(review, ticket, slug)
    ]


def repo_outside_e2e(review: _ReviewRepositories, ticket: "Ticket", slug: str) -> bool:
    """Whether the merge's own repository rule leaves *slug* outside the ticket's mandatory e2e."""
    return bool(get_resolver("mandatory_e2e_repo_outside")(review, ticket, slug))


def e2e_heads(ticket: "Ticket") -> tuple[str, ...]:
    """The heads a green e2e run counts at: the checkouts of the repos in the overlay's mandatory-E2E scope.

    A ticket whose overlay declares no scope, or that records no checkout of a repo in it, keeps every checkout head.
    """
    review = scoped_review(ticket, at_merge=True)
    if review is None:
        return checkout_heads(ticket)
    in_scope = [worktree.checkout_path for worktree, _slug in in_scope_worktrees(ticket, review, at_merge=True)]
    return heads_of(on_disk(in_scope)) if in_scope else checkout_heads(ticket)


def e2e_bypass_heads(ticket: "Ticket", *, require_complete: bool = False) -> tuple[str, ...]:
    """The heads a recorded bypass stands in for: the e2e repos' checkouts, else the one the open MR ships from.

    Never the first checkout by guess: with neither known there is no head, so no bypass counts.
    """
    worktrees = ticket_worktrees(ticket)
    if not worktrees:
        return ()
    review = scoped_review(ticket)
    in_scope = (
        [worktree.checkout_path for worktree, _slug in in_scope_worktrees(ticket, review, worktrees=worktrees)]
        if review is not None
        else []
    )
    paths = in_scope or [mr_worktree_path(ticket)]
    heads = heads_of(on_disk(paths))
    return () if require_complete and len(heads) != len(paths) else heads


def heads_a_ship_waits_to_open(ticket: "Ticket") -> tuple[str, ...]:
    """The commit of a ticket with no open MR and no e2e repo: of its only checkout, or the only one with a change.

    A person's waiver recorded there lifts the browser check of the ship. For the e2e duty a waiver counts by
    :func:`e2e_bypass_heads` alone.
    """
    worktrees, review = ticket_worktrees(ticket), scoped_review(ticket)
    if open_merge_requests(ticket).exists() or (
        review is not None and in_scope_worktrees(ticket, review, worktrees=worktrees)
    ):
        return ()
    row = worktrees[0] if len(worktrees) == 1 else worktree_carrying_the_change(ticket)
    return heads_of(on_disk([row.worktree_path])) if row is not None and row.worktree_path else ()


def e2e_bypass_recorded(ticket: "Ticket", *, used_counts: bool = False) -> bool:
    """Whether a person's bypass the overlay accepts is recorded for *ticket* at a head its e2e run counts at.

    The ship gate uses a row up, so only the callers that run after it pass *used_counts*.
    """
    return any(bypass_at(ticket, head, used_counts=used_counts) for head in e2e_bypass_heads(ticket))


def bypass_at(ticket: "Ticket", head: str, *, used_counts: bool = True) -> bool:
    bypasses = cast("type[E2EBypassApproval]", apps.get_model("core", "E2EBypassApproval"))
    return bypasses.allowed_row_exists(ticket, head, used_counts=used_counts)


def is_current_head(ticket: "Ticket", sha: str) -> bool:
    """Whether *sha* (full or abbreviated) is a head the ticket's e2e run counts at."""
    return any(is_commit_prefix(sha, head) for head in e2e_heads(ticket))
