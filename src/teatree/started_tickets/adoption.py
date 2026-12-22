"""Register the checkout a ticket's work sits in as its worktree row, through core's adoption guards."""

import logging
from contextlib import AbstractContextManager
from dataclasses import dataclass
from functools import partial

from teatree.core.intake.ticket_repos import MADE_BY_ITS_RUN, Claim, record_ticket_repos
from teatree.core.models import Ticket
from teatree.core.models.ticket_worktree_checks import WorktreeProbeUnverifiableError
from teatree.core.provision.worktree_adopt import (
    WorktreeAdoptError,
    adopt_worktree_for_ticket,
    path_owner_for,
    read_adoption_git,
)
from teatree.started_tickets.issue_ref import IssueRef
from teatree.started_tickets.window import run_in_window
from teatree.started_tickets.workspace import Checkout, Workspace
from teatree.utils.git_replay import read_ahead
from teatree.utils.git_worktree_query import repo_name_for_checkout

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class AdoptionPlan:
    checkouts: tuple[Checkout, ...] = ()
    notes: tuple[str, ...] = ()


def plan(ticket: Ticket, workspace: Workspace) -> AdoptionPlan:
    """Confident, unregistered checkouts only, one per repo: a ticket with a row needs one holding work."""
    ref = IssueRef.of(ticket)
    if ref is None:
        return AdoptionPlan()
    rowless = not ticket.worktrees.exists()
    by_repo: dict[str, list[Checkout]] = {}
    notes: list[str] = []
    for checkout in workspace.candidates(ticket, ref):
        if not checkout.readable or path_owner_for(checkout.path) is not None:
            continue
        if checkout.claim_of(ticket) is Claim.CONTESTED:
            notes.append(f"{checkout.path} may be another ticket's with number {ref.number}; not adopted")
            continue
        by_repo.setdefault(repo_name_for_checkout(checkout.path), []).append(checkout)
    chosen: list[Checkout] = []
    for repo, found in by_repo.items():
        if len(found) > 1:
            notes.append(
                f"{len(found)} checkouts of {repo} match ({', '.join(str(c.path) for c in found)}); none adopted"
            )
        elif rowless or _ahead(ticket, found[0]):
            chosen.append(found[0])
    return AdoptionPlan(tuple(chosen), tuple(notes))


def _ahead(ticket: Ticket, checkout: Checkout) -> bool:
    try:
        return checkout.holds_shippable_work(ticket)
    except WorktreeProbeUnverifiableError:
        return False


def read_git_before_adopting(plan_: AdoptionPlan) -> AbstractContextManager[None]:
    """Read the git :func:`adopt` reads for each planned checkout now, before the write window it adopts in opens."""
    return read_ahead(partial(_adoption_reads, plan_))


def _adoption_reads(plan_: AdoptionPlan) -> None:
    for checkout in plan_.checkouts:
        read_adoption_git(str(checkout.path))
        repo_name_for_checkout(checkout.path)


def adopt(ticket: Ticket, plan_: AdoptionPlan) -> list[str]:
    """One note per checkout: adopted, or the guard's own refusal, which names its remedy."""
    notes: list[str] = []
    for checkout in plan_.checkouts:
        try:
            adopt_worktree_for_ticket(ticket, cwd=str(checkout.path))
        except WorktreeAdoptError as exc:
            notes.append(f"{checkout.path} was not adopted: {exc}")
        else:
            record_branch(ticket, checkout)
            record_ticket_repos(ticket, [repo_name_for_checkout(checkout.path)], reason=MADE_BY_ITS_RUN)
            notes.append(f"adopted {checkout.path}")
    return notes


def record_branch(ticket: Ticket, checkout: Checkout) -> None:
    """The ticket's first row names its branch, as core's adopt does; a later repo on another branch is core's split."""
    rows = list(ticket.worktrees.order_by("pk"))
    base = checkout.branch if len(rows) == 1 else str((ticket.extra or {}).get("branch") or rows[0].branch)
    split = {repo_name_for_checkout(checkout.path): checkout.branch} if checkout.branch != base else {}
    ticket.merge_extra(set_keys={"branch": base}, merge_into_dicts={"branches": split} if split else None)


def record_checkouts(ticket: Ticket) -> list[str]:
    """Adopt the checkouts a rowless ticket's run made by hand, so the next run and every later phase find their row."""
    ref = IssueRef.of(ticket)
    if ref is None or ticket.worktrees.exists() or not ticket.has_checkout_source:
        return []
    try:
        planned = plan(ticket, Workspace.scan(ticket.overlay, ref.number))
    except Exception:  # a run is never withheld for its checkouts
        logger.exception("Reading the checkouts of ticket %s failed", ticket.pk)
        return []
    if not planned.checkouts:
        return list(planned.notes)
    return [
        *planned.notes,
        *run_in_window(
            lambda: _adopt_rowless(ticket.pk, planned),
            lambda text: [text],
            "Recording the checkouts of ticket %s failed",
            ticket.pk,
            preflight=read_git_before_adopting(planned),
        ),
    ]


def _adopt_rowless(ticket_pk: int, planned: AdoptionPlan) -> list[str]:
    locked = Ticket.objects.select_for_update().get(pk=ticket_pk)  # select-for-update: caller-atomic
    return [] if locked.worktrees.exists() else adopt(locked, planned)
