"""Worktree resolution + follow-up-PR adoption for ``pr create``.

Extracted from ``pr.py`` (module-health LOC cap): the worktree-or-adopt
resolution is a cohesive helper the command composes. ``WorktreeMissingError``
lives here (re-exported by ``pr.py`` so ``pr.WorktreeMissingError`` keeps
resolving) because the resolver returns it.
"""

import logging
from pathlib import Path
from typing import TYPE_CHECKING, TypedDict, cast

from teatree.core.intake.resolve import WorktreeNotFoundError, _reject_main_clone
from teatree.core.invocation_cwd import INVOCATION_CWD_ENV, declared_invocation_cwd_with_problem, invocation_cwd
from teatree.core.models import Ticket, Worktree
from teatree.core.models.shippable_work import ship_bearings, worktree_carrying_the_change
from teatree.core.models.ticket_review_state import has_passed_review
from teatree.core.provision.worktree_adopt import NotAWorktreeError, WorktreeAdoptError, adopt_worktree_for_ticket
from teatree.core.runners.ship import ShipWorktreeAmbiguousError, resolve_and_reconcile_branch, resolve_ship_worktree
from teatree.core.runners.ship_branch import ShipBranchRefusedError
from teatree.core.worktree.path_lookup import WorktreePathLookup

if TYPE_CHECKING:
    from teatree.core.models.types import TicketExtra

logger = logging.getLogger(__name__)


class WorktreeMissingError(TypedDict):
    error: str


def _worktree_missing_error(ticket: Ticket) -> WorktreeMissingError:
    """Refuse a ship with no worktree row — naming the follow-up recovery when apt.

    A ticket that already passed review but whose ``Worktree`` row was torn down
    (the follow-up-PR-on-a-terminal-ticket case) is told to adopt the
    current on-disk worktree with ``--adopt-worktree``. A never-provisioned
    ticket gets the plain refusal — adoption is not the right fix there, a proper
    ``workspace ticket`` provision is.
    """
    if has_passed_review(ticket):
        return WorktreeMissingError(
            error=(
                "ticket has no worktree — its prior PR's row was torn down. Pass "
                "--adopt-worktree to attach the current on-disk worktree for a follow-up PR."
            ),
        )
    return WorktreeMissingError(error="ticket has no worktree")


def _unusable_invocation_cwd_error(process_cwd: Path, problem: str) -> WorktreeMissingError:
    """Name the missing or unusable declaration; bare "not a git worktree" sends operators to the fallback path."""
    return WorktreeMissingError(
        error=(
            f"Refusing to adopt: {problem}, so adoption fell back to the "
            f"process cwd {process_cwd}, which is not a git worktree. Under the host launcher that is "
            "the container's WORKDIR rather than where you stood — run pr create from the "
            f"follow-up PR's worktree, or export {INVOCATION_CWD_ENV} to its container-side path."
        ),
    )


def _adopt_invoking_worktree(ticket: Ticket) -> Worktree | WorktreeMissingError:
    """Attach the INVOKING on-disk worktree to *ticket*, or say why it could not be.

    The directory is the DECLARED invocation cwd, falling back to the process cwd when
    nothing declared one (a host-native run, unchanged). The split is
    :func:`~teatree.core.invocation_cwd.declared_invocation_cwd_with_problem` rather than
    ``invocation_cwd`` because only the absence tells a propagation failure from an
    operator genuinely standing outside a worktree.

    A worktree this ticket already records resolves to that row, so adoption is
    idempotent; otherwise it goes through the guarded core seam and any guardrail
    failure surfaces as the :class:`WorktreeMissingError` contract.
    """
    declared, problem = declared_invocation_cwd_with_problem()
    cwd = declared if declared is not None else Path.cwd()
    recorded = WorktreePathLookup().match(str(cwd), ancestors=False)
    if recorded is not None and recorded.ticket_id == ticket.pk:
        try:
            _reject_main_clone(recorded)
        except WorktreeNotFoundError as exc:
            return WorktreeMissingError(error=str(exc))
        return recorded
    try:
        return adopt_worktree_for_ticket(ticket, cwd=str(cwd))
    except NotAWorktreeError as exc:
        if declared is None and problem:
            return _unusable_invocation_cwd_error(cwd, problem)
        return WorktreeMissingError(error=str(exc))
    except WorktreeAdoptError as exc:
        return WorktreeMissingError(error=str(exc))


def _resolve_or_adopt_worktree(ticket: Ticket, *, adopt_worktree: bool) -> Worktree | WorktreeMissingError:
    """Return *ticket*'s worktree row, adopting the invoking one for a follow-up PR.

    ``--adopt-worktree`` means what its help says: the INVOKING on-disk worktree is the
    row, whether or not the ticket already has others. A ticket spanning several repos
    always has others — :func:`_adopt_invoking_worktree` owns that path.

    Without the flag: the ticket's first row, else the refusal (naming the
    recovery when apt).
    """
    if adopt_worktree:
        return _adopt_invoking_worktree(ticket)
    worktree = ticket.worktrees.first()
    if worktree is not None:
        return worktree
    return _worktree_missing_error(ticket)


def resolve_ship_target(ticket: Ticket, fallback: Worktree, *, adopted: bool) -> Worktree | WorktreeMissingError:
    """Record where the operator stands, then resolve + reconcile the ship's worktree.

    A ticket can span several PRs, so what ShipExecutor must push is the
    INVOKING worktree's current git branch, never the earliest ``worktrees.first()``
    row. The cwd those bearings are read from is the DECLARED one — under the
    containerized ``t3`` the process cwd is the image WORKDIR and carries no
    checkout at all, so ``"."`` recorded nothing and the ship silently fell
    through to another repo's stale row. Both the invoking PATH and its branch are
    recorded, because the canonical ``<workspace>/<branch>/<repo-leaf>`` layout
    puts two repos on the same branch name and only the path tells them apart.
    They persist on ``ticket.extra`` rather than being re-read live, because the
    async ``execute_ship`` worker resolves the same row in a process that never
    saw the operator's cwd. The recorded branch is reconciled to the
    worktree's actual one before any gate reads it. When the invoking checkout
    has nothing ahead and exactly one other checkout of the ticket does, that
    one ships instead and its bearings are recorded — unless the run *adopted* the
    invoking checkout, which then stays the explicit target.
    """
    bearings = ship_bearings(str(invocation_cwd()))
    if bearings:
        ticket.merge_extra(set_keys=cast("TicketExtra", bearings))
    try:
        ship_worktree = resolve_ship_worktree(ticket, cast("TicketExtra", ticket.extra or {})) or fallback
    except ShipWorktreeAmbiguousError as exc:
        return WorktreeMissingError(error=str(exc))
    carrier = None if adopted else worktree_carrying_the_change(ticket)
    if carrier is not None and carrier.pk != ship_worktree.pk:
        logger.info(
            "ticket %s: shipping %s, the checkout with the commits, not %s where the run stands",
            ticket.pk,
            carrier.checkout_path,
            ship_worktree.worktree_path,
        )
        ship_worktree = carrier
        ticket.merge_extra(set_keys=cast("TicketExtra", ship_bearings(carrier.checkout_path)))
    repo_path = ship_worktree.checkout_path
    if repo_path:
        try:
            resolve_and_reconcile_branch(ticket, ship_worktree, repo_path)
        except ShipBranchRefusedError as exc:
            return WorktreeMissingError(error=str(exc))
    return ship_worktree
