"""The ordered pre-``MergeClear.issue`` gate chain for ``ticket clear``.

Owns the command-layer pre-issuance gating so :mod:`ticket` stays a thin
dispatcher. Each gate runs BEFORE issuance, so a CLEAR — if issued —
already points at a current, conflict-free, end-to-end-mergeable SHA.

Branch-currency (:mod:`_clear_branch_currency`) refuses when
``reviewed_sha`` trails the target AND merging would textually conflict
(behind-but-clean is allowed). Migration-fork
(:mod:`_clear_migration_fork`) refuses when the merged tree would fork the
migration graph (two migrations off one parent) — each branch is linear in
isolation, so only the merged tree exposes the leaf collision the post-merge
``migrate`` rejects with 'Conflicting migrations detected'. Mandatory-E2E (:func:`evaluate_e2e_mandatory`) refuses a
customer-display-impacting change lacking green E2E evidence (or a single-use
bypass) at the reviewed tree, and refuses as DID NOT RUN when the changed-file
diff cannot be read. The merge request's owner is resolved first. The same verdict used
at merge judges its own repository at the reviewed head, from its checkout or its forge.
"""

import dataclasses
from functools import partial
from typing import TYPE_CHECKING, cast

from teatree.core import forge_host_factory
from teatree.core.management.commands._clear_branch_currency import check_clear_branch_currency
from teatree.core.management.commands._clear_migration_fork import check_clear_migration_fork
from teatree.core.merge.sha_bind import read_at_bound_head
from teatree.core.merge.ticket_gates import merge_e2e_refusal
from teatree.core.merge.ticket_resolution import resolve_gated_ticket
from teatree.core.modelkit.forge_diff import ForgeDiff
from teatree.core.modelkit.gate_verdict import EvidenceUnavailableError
from teatree.core.modelkit.project_repo_identity import project_repo_identity_for_ticket
from teatree.core.models import PullRequest
from teatree.core.review.approved_head import counted_approver_at
from teatree.types import RawAPIDict
from teatree.utils.forge import pull_request_url
from teatree.utils.pr_ref import PrRef
from teatree.utils.url_slug import pr_ref_from_url

if TYPE_CHECKING:
    from teatree.core.models import ClearRequest, Ticket
    from teatree.core.models.types import TicketExtra


def resolve_clear_changed_files(ticket: "Ticket", slug: str = "", *, head: str = "HEAD") -> list[str]:
    """Resolve the INVOKING worktree's diff for the CLEAR-side E2E gate.

    A *slug* on a ticket spanning several repos names the merge request being cleared,
    so the diff is read from that repo's checkout instead.

    Lives in the command layer (not the domain gate) so the integration-layer
    git-diff helper is reached from a layer allowed to depend on it. Shares the
    canonical :func:`resolve_ship_worktree` so the CLEAR side classifies
    the same tree the ship side does — the checkout the CLEAR acts on, recorded on
    ``extra['ship_invoking_path']`` (its branch the fallback) — not the ticket's
    earliest (often already-merged) worktree row a reused multi-workstream ticket
    carries.
    Returns the changed-file list against the resolved diff base. Raises when the
    diff cannot be read — an ambiguous worktree, no worktree (never the cwd), a
    failing git — so the gate refuses rather than classifying an empty list.
    """
    from teatree import visual_qa

    return visual_qa.changed_files(repo=_clear_checkout(ticket, slug), head=head)


def resolve_clear_deleted_files(ticket: "Ticket", slug: str = "", *, head: str = "HEAD") -> list[str]:
    """The paths the CLEAR's diff records as deleted, read from the same checkout as its changed files."""
    from teatree.utils import git

    return git.changed_files(repo=_clear_checkout(ticket, slug), head=head, deleted_only=True)


def _checkout_of_repo(ticket: "Ticket", slug: str) -> str:
    identity = project_repo_identity_for_ticket(ticket)
    held = [
        row
        for row in ticket.worktrees.order_by("pk")
        if identity.canonical(row.repo_path).casefold() == slug.casefold()
    ]
    if len(held) != 1:
        msg = f"ticket {ticket.pk} records {len(held)} checkouts of {slug}, so its merge request's diff cannot be read"
        raise EvidenceUnavailableError(msg)
    return held[0].checkout_path


def _clear_checkout(ticket: "Ticket", slug: str) -> str:
    if slug:
        paths = tuple(ticket.worktrees.values_list("repo_path", flat=True))
        identity = project_repo_identity_for_ticket(ticket)
        registered = {value.casefold() for value in identity.project_paths.values()}
        if len(set(paths)) > 1 or slug.casefold() in registered:
            return _checkout_of_repo(ticket, slug)
    from teatree.core.runners.ship import ShipWorktreeAmbiguousError, resolve_ship_worktree

    extra = cast("TicketExtra", ticket.extra or {})
    try:
        worktree = resolve_ship_worktree(ticket, extra)
    except ShipWorktreeAmbiguousError as exc:
        msg = f"the CLEAR's worktree is ambiguous: {exc}"
        raise EvidenceUnavailableError(msg) from exc
    if worktree is None:
        msg = f"ticket {ticket.pk} records no worktree, so the reviewed tree's changed files cannot be read"
        raise EvidenceUnavailableError(msg)
    return worktree.checkout_path


def clear_local_refusal(reviewed_sha: str, ticket: "Ticket | None") -> str | None:
    """The refusals the reviewed tree alone decides, read in the CLEAR's checkout; none when it cannot be resolved."""
    if ticket is None:
        return None
    try:
        repo = _clear_checkout(ticket, "")
    except EvidenceUnavailableError:
        return None
    if not repo:
        return None
    return check_clear_branch_currency(reviewed_sha, ticket, repo) or check_clear_migration_fork(
        reviewed_sha, ticket, repo
    )


def clear_preflight_refusal(
    reviewed_sha: str, ticket: "Ticket | None", *, slug: str = "", pr_id: int = 0
) -> str | None:
    """First refusal from the ordered pre-``MergeClear.issue`` gate chain, else ``None``."""
    return clear_local_refusal(reviewed_sha, ticket) or clear_e2e_refusal(reviewed_sha, ticket, slug=slug, pr_id=pr_id)


def _adopted_request_diff(ticket: "Ticket", ref: PrRef, head: str) -> ForgeDiff | None:
    origin = pr_ref_from_url(ticket.issue_url or "")
    if origin is None or not origin.same_pr(ref) or ticket.worktrees.exists():
        return None
    url = PullRequest.objects.recorded_pr_url(slug=ref.slug, pr_id=ref.pr_id, host_kind=origin.host_kind)
    recorded = pr_ref_from_url(url)
    if recorded is None or not origin.same_pr(recorded):
        return None

    def read() -> list[RawAPIDict]:
        host = forge_host_factory.code_host_for_url(url, ticket.overlay)
        if host is None:
            msg = f"no forge reader for {url}"
            raise EvidenceUnavailableError(msg)
        read_head = partial(host.fetch_live_head_sha, slug=ref.slug, pr_id=ref.pr_id)
        return read_at_bound_head(head, read_head, partial(host.get_pr_diff, repo=ref.slug, pr_iid=ref.pr_id))

    return ForgeDiff(read)


def clear_e2e_refusal(reviewed_sha: str, ticket: "Ticket | None", *, slug: str = "", pr_id: int = 0) -> str | None:
    ref = PrRef(slug, pr_id, host_kind="")
    holder = resolve_gated_ticket(slug=slug, pr_id=pr_id) or ticket
    if holder is None:
        return merge_e2e_refusal(None, ref, reviewed_sha, None) or None
    adopted = _adopted_request_diff(holder, ref, reviewed_sha)
    return (
        merge_e2e_refusal(
            holder,
            ref,
            reviewed_sha,
            adopted.paths if adopted else partial(resolve_clear_changed_files, holder, slug, head=reviewed_sha),
            adopted.deleted if adopted else partial(resolve_clear_deleted_files, holder, slug, head=reviewed_sha),
        )
        or None
    )


def counted_reviewer(request: "ClearRequest", verdict_slug: str) -> "ClearRequest":
    """*request*, marked when its reviewer is the approver the product-merge rule counts at the reviewed head."""
    url = pull_request_url(request.host_kind or "gitlab", verdict_slug, request.pr_id)
    approved = counted_approver_at(request.reviewer_identity, url, request.reviewed_sha.strip().lower())
    return dataclasses.replace(request, approved_at_head=approved)
