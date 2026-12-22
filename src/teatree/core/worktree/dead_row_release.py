"""Release registered ``Worktree`` rows whose checkout is provably dead — and nothing else.

``t3 doctor check`` FAILs on a registered row whose directory never was a git checkout:
every git-driven pass over it silently no-ops, so the row is dead weight that also
skews the concurrency cap and ``workspace relocate``. The remedy it prints is
``workspace clean-all``, which does resolve it — as one pass inside a sweep that also
prunes local branches, drops databases, reaps docker projects, and removes
directories. An operator who needs only the rows cleared should not have to authorise
all of that, and on a host running a live stack the wider blast radius is the reason
they will not run it at all.

This module is the narrow alternative, and "narrow" describes the blast radius, never
the safety bar. It reuses BOTH of the sweep's decisions unchanged: the protection
gates it must clear first (:func:`~teatree.core.cleanup.reap_pre_gates.reap_pre_gate`
— ownership, liveness) and then the classifier that judges the dead
checkout (:func:`~teatree.core.worktree.broken_checkout.classify_broken_checkout`, so
the data-loss standard and its freshness precondition are identical). Only then
does it delete the DB row alone: no directory removed, no branch deleted, no
container, image, database or stash touched. Anything either step cannot positively
clear is KEPT with its reason reported.

The gates are not made moot by the checkout dying. A ``reaper_pinned`` pin and a busy ticket are all decided off the
database or the source clone, so a row mid-delivery is exactly as live as it was before its files went — and releasing
it would drop the operator's protection precisely where the sweep honours it.

Dry-run is the caller's explicit choice and the CLI's default; the preview and the
live run resolve their row set through :func:`plan_dead_row_release`, so they cannot
disagree about scope.
"""

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from teatree.core.cleanup.reap_pre_gates import reap_pre_gate
from teatree.core.models import Worktree
from teatree.core.worktree.broken_checkout import (
    BrokenCheckout,
    BrokenCheckoutVerdict,
    RemoteRefresh,
    classify_broken_checkout,
)
from teatree.core.worktree.checkout_gitdir import never_a_ticket_checkout
from teatree.core.worktree.worktree_location import resolve_worktree_path


class DeadRowDisposition(StrEnum):
    """Why a dead-checkout row may or may not be released."""

    RELEASABLE = "releasable"
    HOLDS_WORK = "holds-work"
    UNVERIFIABLE = "unverifiable"
    PROTECTED = "protected"


_FROM_CHECKOUT_STATE = {
    BrokenCheckout.RELEASABLE: DeadRowDisposition.RELEASABLE,
    BrokenCheckout.HOLDS_WORK: DeadRowDisposition.HOLDS_WORK,
    BrokenCheckout.UNVERIFIABLE: DeadRowDisposition.UNVERIFIABLE,
}


@dataclass(frozen=True, slots=True)
class DeadRowVerdict:
    """One registered row's disposition, with the identifiers an operator reads."""

    worktree_pk: int
    branch: str
    path: str
    disposition: DeadRowDisposition
    reason: str

    @property
    def releasable(self) -> bool:
        return self.disposition is DeadRowDisposition.RELEASABLE


def plan_dead_row_release(workspace: Path) -> list[DeadRowVerdict]:
    """Classify every registered row whose checkout is not a working one. Read-only.

    A row with a LIVE checkout is not this pass's business and is omitted entirely
    rather than reported as a non-candidate: the output is the set of rows an
    operator reached this command for. A row whose directory is ABSENT is in that
    set — see :func:`_absent_directory_verdict` — even though nothing here can
    release it. The classifier decides that SCOPE question; :func:`_verdict_for`
    then decides the row's disposition.
    """
    return _plan_rows(workspace, refresh=RemoteRefresh())[0]


def _plan_rows(
    workspace: Path, *, refresh: RemoteRefresh, stop: Callable[[], bool] = lambda: False
) -> tuple[list[DeadRowVerdict], bool]:
    """The verdicts, and whether every row was classified before *stop* said the pass is out of time."""
    verdicts: list[DeadRowVerdict] = []
    for row in Worktree.objects.select_related("ticket").order_by("pk"):
        if stop():
            return verdicts, False
        if (verdict := _classify_row(row, workspace=workspace, refresh=refresh)) is not None:
            verdicts.append(verdict)
    return verdicts, True


def _classify_row(row: Worktree, *, workspace: Path, refresh: RemoteRefresh) -> DeadRowVerdict | None:
    """One row's disposition, or ``None`` when its LIVE checkout puts it out of scope."""
    path = Path(resolve_worktree_path(workspace, row))
    if why := never_a_ticket_checkout(path, row.branch):
        # No gate is asked: the row never was a checkout of its ticket, so no pin, hold or lease speaks for it.
        reason = f"{why}, which no ticket works in; only the row goes"
        return DeadRowVerdict(int(row.pk), row.branch, str(path), DeadRowDisposition.RELEASABLE, reason)
    checkout = _absent_directory_verdict(row, workspace=workspace) or classify_broken_checkout(
        row, workspace=workspace, refresh=refresh
    )
    if checkout.state is BrokenCheckout.LIVE_CHECKOUT:
        return None
    return _verdict_for(row, workspace=workspace, checkout=checkout)


def _absent_directory_verdict(row: Worktree, *, workspace: Path) -> BrokenCheckoutVerdict | None:
    """An UNVERIFIABLE verdict for a row with no directory here; ``None`` when there is one.

    The classifier answers ``LIVE_CHECKOUT`` for an absent directory, which is the
    right answer for the reapers that own an ordinary reaped worktree and the wrong
    one here: it silently empties the plan of the rows this command is reached for,
    so an operator staring at a row whose checkout went missing is told there is
    nothing to look at.

    The verdict is UNVERIFIABLE and never RELEASABLE. An absent directory is not
    evidence of death — a checkout created in another execution context is absent
    from here in exactly that way — and the row is the registry's only handle on the
    branch. Provisioning re-materialises the checkout on the next pass, which is the
    remedy the reason names.
    """
    path = Path(resolve_worktree_path(workspace, row))
    if path.is_dir():
        return None
    return BrokenCheckoutVerdict(
        BrokenCheckout.UNVERIFIABLE,
        f"nothing exists at {path} in this execution context, which a checkout created elsewhere looks "
        "exactly like — so the row is kept. Re-run provisioning for the ticket to re-materialise the checkout.",
    )


def _verdict_for(row: Worktree, *, workspace: Path, checkout: BrokenCheckoutVerdict) -> DeadRowVerdict:
    """One in-scope row's disposition — a protection gate first, else the classifier.

    The gate takes precedence for the same reason ``clean-all`` consults it first: it is
    why the row is kept, so it is what the operator has to read. Reporting a pinned row
    as merely "holds work" would name the wrong obstacle.
    """
    gate = reap_pre_gate(row, workspace=workspace)
    return DeadRowVerdict(
        worktree_pk=int(row.pk),
        branch=row.branch,
        path=str(resolve_worktree_path(workspace, row)),
        disposition=DeadRowDisposition.PROTECTED if gate else _FROM_CHECKOUT_STATE[checkout.state],
        reason=gate.reason if gate else checkout.reason,
    )


@dataclass(frozen=True, slots=True)
class DeadRowReleaseOutcome:
    """What the pass classified and what it actually deleted.

    The engine returns DATA and renders on request, the way ``run_relocate`` does,
    so the CLI can emit a structured payload on the machine channel and the same
    verdicts as prose on the human one — one classification, two renderings, which
    is what stops the two surfaces disagreeing about scope.
    """

    applied: bool
    verdicts: tuple[DeadRowVerdict, ...]
    released_pks: frozenset[int]
    complete: bool = True

    def render(self) -> list[str]:
        """One operator-readable line per classified row."""
        lines: list[str] = []
        for verdict in self.verdicts:
            if not verdict.releasable:
                lines.append(f"KEPT '{verdict.branch}' (worktree {verdict.worktree_pk}): {verdict.reason}")
            elif verdict.worktree_pk in self.released_pks:
                lines.append(
                    f"Released row for '{verdict.branch}' (worktree {verdict.worktree_pk}); "
                    f"directory and branch left untouched at {verdict.path}"
                )
            else:
                lines.append(f"WOULD RELEASE '{verdict.branch}' (worktree {verdict.worktree_pk}): {verdict.reason}")
        return lines


def release_dead_rows(
    workspace: Path, *, dry_run: bool, stop: Callable[[], bool] = lambda: False
) -> DeadRowReleaseOutcome:
    """Release the provably-dead rows, or preview them under *dry_run*.

    Each release is re-decided immediately before its delete, because the plan is
    slow — a git probe per row and a network refresh per clone — and every gate it
    consulted can change under it: an operator pins a row, a ticket goes busy, or
    provisioning re-materialises the checkout. Acting on the plan's minutes-old
    verdict would delete the registry's only handle on work that became live.
    Revalidation deliberately holds no transaction across those probes: a transaction
    spanning a subprocess holds its row locks and wedges the control plane.

    The delete is a plain row delete — never ``cleanup_worktree``, whose job is to tear
    down the git worktree, the branch, the database and the docker artifacts. Here the
    checkout is already gone and the surviving on-disk directory may hold files nothing
    has proven redundant, so removing it belongs to the operator — reached through
    ``workspace salvage``, since no automatic pass removes a checkout directory — never
    to a row release.
    """
    refresh = RemoteRefresh()
    planned, complete = _plan_rows(workspace, refresh=refresh, stop=stop)
    verdicts = tuple(planned)
    released: set[int] = set()
    for verdict in verdicts:
        if not verdict.releasable or dry_run:
            continue
        if not _still_releasable(verdict, workspace=workspace, refresh=refresh):
            continue
        Worktree.objects.filter(pk=verdict.worktree_pk).delete()
        released.add(verdict.worktree_pk)
    return DeadRowReleaseOutcome(
        applied=not dry_run, verdicts=verdicts, released_pks=frozenset(released), complete=complete
    )


def _still_releasable(verdict: DeadRowVerdict, *, workspace: Path, refresh: RemoteRefresh) -> bool:
    """Re-decide *verdict* against the live row; the memoised *refresh* keeps it one round trip."""
    row = Worktree.objects.select_related("ticket").filter(pk=verdict.worktree_pk).first()
    if row is None:
        return False
    current = _classify_row(row, workspace=workspace, refresh=refresh)
    return current is not None and current.releasable


__all__ = [
    "DeadRowDisposition",
    "DeadRowReleaseOutcome",
    "DeadRowVerdict",
    "plan_dead_row_release",
    "release_dead_rows",
]
