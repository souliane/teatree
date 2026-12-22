"""The two ticket-scoped merge gates, run by PR identity at the shared chokepoint.

The anti-vacuity attestation and the rubric done-gate are recorded on the TICKET. The
solo-overlay path reaches the forge through
:func:`~teatree.core.merge.execution.execute_bound_merge` with no CLEAR. Resolving the
ticket from the PR identity makes both gates reachable from the one chokepoint every
merge path crosses.

A missing attestation is a quiet wait: it queues the author's own review of that head, whose result records it there.

A PR no ticket owns is outside these ticket-scoped gates and keeps the upstream
merge path. The review, provenance, draft, lock, and CI guards still apply.
"""

import logging
from typing import TYPE_CHECKING

from teatree.core.gates import anti_vacuity_gate, rubric_gate
from teatree.core.gates.anti_vacuity_gate import AntiVacuityAttestationError
from teatree.core.gates.e2e_mandatory_gate import (
    DiffReader,
    GateInputs,
    GateScope,
    e2e_mandatory_verdict,
    evaluate_e2e_mandatory,
    standing_e2e_verdict,
    waiver_stands_at_head,
)
from teatree.core.gates.e2e_repo_scope import covers_repo
from teatree.core.gates.rubric_gate import RubricNotSatisfiedError
from teatree.core.merge.errors import MergeAwaitingError, MergePreconditionError
from teatree.core.merge.second_opinion_gate import registered_overlays
from teatree.core.merge.ticket_resolution import related_gated_tickets, resolve_gated_ticket
from teatree.core.modelkit.diff_scope import forge_listed
from teatree.core.modelkit.gate_verdict import EvidenceUnavailableError, Pass, Verdict, read_or_refuse
from teatree.core.models import Task, Ticket
from teatree.core.models.self_review import queue_review_of
from teatree.core.models.ticket_status import pr_open_hold
from teatree.core.review.rubric_grading import queue_grading_review_after_refusal
from teatree.personal_actions import RiskyAction, can_act
from teatree.utils.pr_ref import PrRef

if TYPE_CHECKING:
    from collections.abc import Callable

    from teatree.core.overlay import OverlayBase

logger = logging.getLogger(__name__)


def assert_ticket_scoped_gates(
    ref: PrRef, *, head_sha: str, read_diff: DiffReader | None = None, read_deleted: DiffReader | None = None
) -> None:
    """Run the anti-vacuity + rubric gates at the SHARED merge chokepoint, by PR identity.

    The ticket is resolved through the SAME
    :func:`~teatree.core.merge.ticket_resolution.resolve_gated_ticket` the sibling
    quality gate already calls at this chokepoint (PR ledger first, CLEAR second, both
    case-insensitive) — a second resolver here is how the four-way slug divergence got
    built, so there is deliberately only one.


    Both gates are recorded on a ticket. A PR with no owning ticket has no ticket
    evidence to grade, so these two gates return after logging its scope.
    """
    slug, pr_id = ref.slug, ref.pr_id
    ticket = resolve_gated_ticket(slug=slug, pr_id=pr_id)
    if ticket is None:
        logger.warning("merge of %s#%s is outside the ticket-scoped gates: no owning ticket resolves", slug, pr_id)
        if refusal := _screen_repo_with_no_ticket(slug, pr_id):
            raise MergePreconditionError(refusal)
        return
    if hold := pr_open_hold(ticket):
        msg = f"the merge waits for {hold}: no unapproved CI definition reaches the default branch"
        raise MergeAwaitingError(msg)
    forge_diff = read_diff or _no_diff_reader
    if refusal := merge_e2e_refusal(ticket, ref, head_sha, lambda: forge_listed(forge_diff()), read_deleted):
        ticket.schedule_e2e_held_at_merge(head_sha, reason=refusal)
        raise MergePreconditionError(refusal)
    try:
        attestation_error: AntiVacuityAttestationError | None = None
        for candidate in related_gated_tickets(slug=slug, pr_id=pr_id):
            try:
                anti_vacuity_gate.check_anti_vacuity_attestation(candidate, head_sha, transition="merge")
                break
            except AntiVacuityAttestationError as exc:
                attestation_error = attestation_error or exc
        else:
            if attestation_error is not None:
                raise attestation_error
            anti_vacuity_gate.check_anti_vacuity_attestation(ticket, head_sha, transition="merge")
        rubric_gate.check_rubric_satisfied(ticket, head_sha, transition="merge", read_diff=read_diff)
    except RubricNotSatisfiedError as exc:
        queue_grading_review_after_refusal(ticket, slug=slug, pr_id=pr_id, head_sha=head_sha)
        raise MergePreconditionError(str(exc)) from exc
    except AntiVacuityAttestationError as exc:
        queue_the_attesting_review(ticket, head_sha, repo=slug)
        raise MergeAwaitingError(str(exc)) from exc


def _no_diff_reader() -> list[str]:
    msg = "no diff reader was given, so the changed files are unread"
    raise RuntimeError(msg)


def merge_waits_for_e2e() -> bool:
    """Whether this instance's merges ask for the e2e evidence a change owes."""
    return not can_act(RiskyAction.MERGE_WITHOUT_E2E)


def merge_e2e_verdict(inputs: GateInputs, *, before_review: bool = False, spend_waiver: bool = True) -> Verdict:
    """A green published run that read the changed files, or the owner's waiver for the head, spent here before or not.

    The action list must resolve even for evidence that already serves the change.
    """
    if can_act(RiskyAction.MERGE_WITHOUT_E2E, before_review=before_review and not inputs.unread_diff):
        return Pass()
    if not spend_waiver:
        return standing_e2e_verdict(inputs, blocked_lifts=False)
    if inputs.evidence_serves(blocked_lifts=False):
        return Pass()
    verdict = e2e_mandatory_verdict(inputs, require_diff_for_evidence=True, blocked_lifts=False)
    return Pass() if not isinstance(verdict, Pass) and waiver_stands_at_head(inputs) else verdict


def repo_e2e_refusal(
    ticket: Ticket,
    scope: GateScope,
    read_head: "Callable[[], str]",
    read_diff: DiffReader,
    read_deleted: DiffReader | None = None,
) -> str:
    """Why *ticket* owes E2E evidence at its head for this repository and transition.

    The one judgement the ship, the merge, the CLEAR before it and the armed auto-merge check all ask.
    """
    return evaluate_e2e_mandatory(
        ticket,
        read_head=read_head,
        read_diff=read_diff,
        read_deleted=read_deleted,
        scope=scope,
    )


def merge_e2e_refusal(
    ticket: Ticket | None,
    ref: PrRef,
    head_sha: str,
    read_diff: "Callable[[], list[str]] | None",
    read_deleted: "Callable[[], list[str]] | None" = None,
) -> str:
    """Why the merge's e2e judgement holds *ref* at *head_sha*, ``""`` when it passes, on the forge or CLEAR diff."""
    if ticket is None:
        return _screen_repo_with_no_ticket(ref.slug, ref.pr_id)
    scope = GateScope(repo_slug=ref.slug, judge=merge_e2e_verdict, repo_host=ref.host)
    return repo_e2e_refusal(ticket, scope, lambda: head_sha, read_diff or _no_diff_reader, read_deleted)


def overlays_checking_merge_e2e(slug: str) -> "tuple[OverlayBase, ...]":
    """The overlays whose mandatory E2E scope covers the request when merge checks E2E."""
    return read_or_refuse("the mandatory E2E scope and action list", lambda: _checking_overlays(slug))


def _checking_overlays(slug: str) -> "tuple[OverlayBase, ...]":
    overlays = registered_overlays()
    if not overlays:
        msg = "no registered overlay can resolve the mandatory E2E scope"
        raise MergePreconditionError(msg)
    covered = tuple(overlay for overlay in overlays if covers_repo(overlay, slug))
    return covered if merge_waits_for_e2e() else ()


def _screen_repo_with_no_ticket(slug: str, pr_id: int) -> str:
    try:
        covered = overlays_checking_merge_e2e(slug)
    except EvidenceUnavailableError as exc:
        return str(exc)
    if covered:
        return f"{slug}#{pr_id} has no ticket, so no posted e2e run proves its screen changes: refusing to merge"
    return ""


def queue_the_attesting_review(ticket: Ticket, head_sha: str, *, repo: str) -> None:
    """The author's own review of *head_sha* records the attestation there; none is queued over an open task."""
    if ticket.role != Ticket.Role.AUTHOR or ticket.tasks.filter(status__in=Task.Status.active()).exists():
        return
    try:
        queued = queue_review_of(ticket, head_sha, repo=repo)
        logger.log(queued.log_level, "Ticket %s: %s", ticket.pk, queued.message)
    except Exception:
        logger.exception("could not queue the review that attests ticket %s at %s", ticket.pk, head_sha[:12])
