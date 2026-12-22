"""A landing round: the oldest ready requests of one repository, merged in order into one carrier branch."""

from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Final

from teatree.core.merge.head_overlap import OpenHead
from teatree.core.models import ReviewVerdict, Ticket
from teatree.core.models.carrier_freeze import frozen_by_carrier
from teatree.core.models.review_verdict import HeadVerdictState
from teatree.utils import git
from teatree.utils.git_worktree import worktree_add
from teatree.utils.target_merge import fetch_target, merge_fetched_target

ROUND_SIZE: Final = 5
READY_FOR: Final = timedelta(minutes=30)
REBUILD_RETRY: Final = timedelta(minutes=30)
CONFLICTS_WITH_THE_ROUND: Final = "it conflicts with the requests merged before it"


class RoundAssemblyError(RuntimeError):
    """The target could not be fetched or the carrier branch could not be started."""


@dataclass(frozen=True, slots=True)
class RoundPlan:
    members: tuple[OpenHead, ...]
    passed_over: tuple[tuple[OpenHead, str], ...]


@dataclass(frozen=True, slots=True)
class Assembly:
    branch: str
    checkout: Path
    head: str
    merged: tuple[OpenHead, ...]
    conflicted: tuple[OpenHead, ...]

    def left_out(self, plan: RoundPlan) -> tuple[tuple[OpenHead, str], ...]:
        """Every open head the round does not carry, with why, the conflicting members first."""
        conflicting = tuple((head, CONFLICTS_WITH_THE_ROUND) for head in self.conflicted)
        return conflicting + plan.passed_over


def plan_round(
    slug: str,
    heads: Sequence[OpenHead],
    *,
    target: str,
    leave_out: Collection[int] = (),
    ready_before: datetime | None = None,
) -> RoundPlan:
    """The oldest ready heads up to :data:`ROUND_SIZE`, and why every other head stays out.

    With *ready_before*, a head counts only once its merge-safe review was recorded by then.
    """
    members: list[OpenHead] = []
    passed_over: list[tuple[OpenHead, str]] = []
    for head in sorted(heads, key=lambda head: head.pr_id):
        why = _why_not_ready(slug, head, target=target, leave_out=leave_out)
        if not why and ready_before is not None and not _ready_by(slug, head, ready_before):
            why = f"it has been ready for less than {READY_FOR.seconds // 60} minutes"
        if not why and len(members) == ROUND_SIZE:
            why = f"the round already holds the {ROUND_SIZE} oldest ready requests"
        if why:
            passed_over.append((head, why))
        else:
            members.append(head)
    return RoundPlan(tuple(members), tuple(passed_over))


def _why_not_ready(slug: str, head: OpenHead, *, target: str, leave_out: Collection[int]) -> str:
    ticket = Ticket.objects.filter(pk=head.ticket_id).first() if head.ticket_id is not None else None
    checks: tuple[tuple[Callable[[], bool], str], ...] = (
        (lambda: head.pr_id in leave_out, "it was left out by hand"),
        (lambda: bool(head.carries), "it carries a round of its own"),
        (lambda: bool(head.cannot_merge_first), head.cannot_merge_first),
        (lambda: head.target != target, f"it does not merge into {target}"),
        (lambda: ticket is None, "no ticket tracks it"),
        (lambda: ticket is not None and frozen_by_carrier(ticket) is not None, "it rides in another open round"),
        (lambda: not _reviewed_safe(slug, head), "no merge-safe review stands at its head"),
    )
    return next((why for refused, why in checks if refused()), "")


def _reviewed_safe(slug: str, head: OpenHead) -> bool:
    state = ReviewVerdict.objects.effective_state_at(slug=slug, pr_id=head.pr_id, head_sha=head.sha)
    return state is HeadVerdictState.MERGE_SAFE


def _ready_by(slug: str, head: OpenHead, cutoff: datetime) -> bool:
    at_head = ReviewVerdict.objects.verdicts_at(slug=slug, pr_id=head.pr_id, head_sha=head.sha)
    return any(verdict.is_merge_safe() and verdict.recorded_at <= cutoff for verdict in at_head)


def assemble_round(clone: str, *, target: str, members: Sequence[OpenHead], branch: str, checkout: Path) -> Assembly:
    """Start *branch* at the target's fetched tip in a new checkout and merge each member into it in order.

    Nothing is rebased. A member whose merge conflicts with the ones before it is left out and its merge undone.
    """
    _fetch(clone, target)
    if not worktree_add(clone, str(checkout), branch, start_point=f"origin/{target}"):
        msg = f"{branch} could not be started at origin/{target} in {clone}"
        raise RoundAssemblyError(msg)
    return _merged_in_order(checkout, branch, members)


def reassemble_round(checkout: Path, *, target: str, members: Sequence[OpenHead], branch: str) -> Assembly:
    """Move the carrier's checkout back to the target's fetched tip and merge *members* into it again, in order."""
    _fetch(str(checkout), target)
    git.run_strict(repo=str(checkout), args=["reset", "--hard", "-q", f"origin/{target}"])
    return _merged_in_order(checkout, branch, members)


def _fetch(repo: str, target: str) -> None:
    if not fetch_target(repo, f"origin/{target}"):
        msg = f"origin/{target} could not be fetched into {repo}"
        raise RoundAssemblyError(msg)


def _merged_in_order(checkout: Path, branch: str, members: Sequence[OpenHead]) -> Assembly:
    merged: list[OpenHead] = []
    conflicted: list[OpenHead] = []
    for head in members:
        (conflicted if merge_fetched_target(str(checkout), head.sha).conflict else merged).append(head)
    return Assembly(branch, checkout, git.head_sha(repo=str(checkout)), tuple(merged), tuple(conflicted))
