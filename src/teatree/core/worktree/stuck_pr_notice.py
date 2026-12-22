"""Durable owner decision for a pull-request obligation that keeps failing to drain."""

import dataclasses
import importlib
import logging
from collections.abc import Sequence
from typing import TYPE_CHECKING

from teatree.core.fleet.wire import ClaimLoss
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.pending_pull_request import KEEP_TRYING, STOP_REMINDING, EscalationRequest, PendingPullRequest
from teatree.core.push.pr_withheld import HELD_MERGE_REQUEST
from teatree.core.worktree.branch_classification import effective_default_target
from teatree.core.worktree.branch_landed import RevertRisk, assess_revert_risk

if TYPE_CHECKING:
    from teatree.core.models import Ticket

MARKER_PREFIX = "pending-pr-stuck:"
logger = logging.getLogger(__name__)
_CLAIM_CAUSES = {
    ClaimLoss.STOLEN: "Another run now holds the claim on this branch's work.",
    ClaimLoss.UNREADABLE: "The claim on this branch's work cannot be read, so its holder is unknown.",
    ClaimLoss.MISSING: "The claim this run held on the branch's work no longer exists.",
    ClaimLoss.UNPROVEN: "This run cannot prove the claim on the branch's work is still its own.",
    ClaimLoss.UNAVAILABLE: "The claim on this branch's work could not be checked.",
}


_NOT_PUSHED = ("not on remote", "not pushed")
#: What a refusal says -> what the notice calls it, first match first.
_PLAIN_CAUSES = (
    ("the fleet claim ref infrastructure is unreachable", _CLAIM_CAUSES[ClaimLoss.UNAVAILABLE]),
    ("conflict", "The branch conflicts with its target."),
    ("debt", "A shipping gate is blocking the pull request."),
    ("pr budget", "A shipping gate is blocking the pull request."),
)


def plain_failure_cause(error: str) -> str:
    if error.startswith(HELD_MERGE_REQUEST):
        return f"{error[0].upper()}{error[1:].rstrip('.')}."
    lower = error.lower()
    if any(words in lower for words in _NOT_PUSHED):
        return "The branch has not reached its remote yet."
    if cause := next((text for loss, text in _CLAIM_CAUSES.items() if loss.value in error), None):
        return cause
    return next(
        (cause for words, cause in _PLAIN_CAUSES if words in lower), "The last attempt could not open the pull request."
    )


def _marker(row: PendingPullRequest) -> str:
    return f"{MARKER_PREFIX}{row.pk}"


def _safe_revert_risk(row: PendingPullRequest) -> RevertRisk:
    """Measure whether a merge from *row*'s branch would conflict, never raising into the card path."""
    try:
        return assess_revert_risk(row.repo_path, row.branch, effective_default_target(row.repo_path))
    except Exception:  # noqa: BLE001 — a measurement failure must never block the card
        return RevertRisk()


def _held_branch_owner(row: PendingPullRequest) -> "Ticket | None":
    owner = importlib.import_module("teatree.core.worktree.branch_owner")
    scope = importlib.import_module("teatree.core.intake.repo_scope")
    remote = importlib.import_module("teatree.utils.git_remote_ops")
    try:
        repository = scope.RepoIdentity.from_remote(remote.remote_url(row.repo_path))
    except OSError:
        return None
    return owner.BranchOwnership.resolve(row.branch, repository=repository).accountable


def _ticket_for(row: PendingPullRequest) -> "Ticket | None":
    """A held request is asked about on the ticket holding its branch; any other on the ticket its name numbers."""
    if (row.last_error or row.reason).startswith(HELD_MERGE_REQUEST) and (held := _held_branch_owner(row)):
        return held
    resolve = importlib.import_module("teatree.core.intake.resolve")
    try:
        return resolve.ticket_for_branch(row.branch)
    except resolve.TicketIdentityCollisionError:
        return None


def ask_owner_about_stuck_pr(row: PendingPullRequest) -> None:
    """Raise (or retry raising) the owner card for one overdue obligation, through :func:`raise_card`.

    A branch that resolves to no ticket, or to more than one, is a REFUSAL, not a
    guess: logged, with the obligation left owed for the next tick — never
    mis-attributed to the wrong ticket, and never silently dropped.
    """
    # The card machinery (and the ticket lookup it needs) costs the cold tick nine modules, and a tick with
    # nothing overdue never uses it, so it loads here, when a card is actually raised.
    escalation = importlib.import_module("teatree.core.escalation.raise_card")
    ticket = _ticket_for(row)
    if ticket is None:
        logger.warning("stuck pull-request owner card refused: no single ticket owns branch %r", row.branch)
        return
    facts = escalation.EscalationFacts(
        situation_kind=escalation.SituationKind.PENDING_PR_STUCK,
        dedupe_marker=_marker(row),
        checked=(
            f"The pull request is still owed after {row.drain_attempts} attempts.",
            "The pull-request obligation is still unresolved.",
        ),
        blocker="Only you can stop reminders while a pull request is still owed.",
        subject=f"pending-pr:{row.pk}",
        ticket=ticket,
    )
    escalation.raise_card(
        facts,
        decision=AdminDecision.IRREVERSIBLE,
        private_context={
            "repo_path": row.repo_path,
            "branch": row.branch,
            "drain_attempts": row.drain_attempts,
            "last_error": row.last_error or row.reason,
            "revert_risk": dataclasses.asdict(_safe_revert_risk(row)),
            "fallback_why": plain_failure_cause(row.last_error or row.reason),
            "quoted_text": row.intended_title,
        },
    )


def ask_owner_about_stuck_prs(rows: Sequence[PendingPullRequest]) -> None:
    """Ask once per overdue obligation, leaving an answered, pending, or in-flight card alone without a write."""
    DeferredQuestion.objects.filter(dedupe_marker__startswith=MARKER_PREFIX).release_undecided(
        (KEEP_TRYING, STOP_REMINDING)
    )
    markers = [_marker(row) for row in rows]
    held = set(DeferredQuestion.objects.filter(dedupe_marker__in=markers).values_list("dedupe_marker", flat=True))
    if rows:
        held |= importlib.import_module("teatree.core.escalation.raise_card").held_markers(markers)
    for row in rows:
        if _marker(row) not in held:
            ask_owner_about_stuck_pr(row)


def discharge_stopped(rows: Sequence[PendingPullRequest]) -> None:
    by_marker = {_marker(row): row for row in rows}
    stopped = (
        DeferredQuestion.answered_by_admin([STOP_REMINDING])
        .filter(dedupe_marker__in=list(by_marker))
        .values_list("dedupe_marker", flat=True)
    )
    for marker in stopped:
        PendingPullRequest.objects.discharge(repo_path=by_marker[marker].repo_path, branch=by_marker[marker].branch)


def settle_discharged_stuck_pr_notices() -> None:
    """Settle both the posted card and a still-composing request once the obligation is gone.

    A request composing for an obligation that settled mid-flight would otherwise either
    record a moot card the next tick stales right back out, or sit un-admitted until the
    doctor FAILs on a request nothing needs — the exact noise this ticket exists to cut.
    """
    owed_markers = [f"{MARKER_PREFIX}{pk}" for pk in PendingPullRequest.objects.values_list("pk", flat=True)]
    discharged = DeferredQuestion.owner_pending().filter(dedupe_marker__startswith=MARKER_PREFIX)
    for question in discharged.exclude(dedupe_marker__in=owed_markers):
        question.mark_stale("the pull-request obligation was settled", resolver_id="pending_pr_settled")
    EscalationRequest.objects.filter(
        status=EscalationRequest.Status.PENDING, dedupe_marker__startswith=MARKER_PREFIX
    ).exclude(dedupe_marker__in=owed_markers).delete()
