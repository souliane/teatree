"""Who may approve or clear a pull request on behalf of the factory, read from the records and never from arguments.

One home for both questions. A caller that made the change, a maker or loop role, or the merge request's own author
may neither approve nor clear it. A clear is built from the merge-safe verdict a different reviewer recorded at the
exact reviewed head, so the reviewer, the blast class and the check result come from that record.
"""

from dataclasses import dataclass

from teatree.core.modelkit.phase_tools import VERDICT_REVIEW_PHASES
from teatree.core.models import Session, Task
from teatree.core.models.merge_clear import ClearIssuanceError, MergeClear
from teatree.core.models.pull_request import PullRequest
from teatree.core.models.review_verdict import ReviewVerdict
from teatree.core.models.reviewer_identity import (
    is_non_reviewer_role,
    normalize_reviewer_identity,
    reviewer_independence_refusal,
)
from teatree.core.review.review_candidate import author_is_self
from teatree.utils.pr_ref import PrRef


@dataclass(frozen=True, slots=True)
class ClearBasis:
    """The CLEAR fields of one recorded merge-safe verdict: nothing in them comes from the caller."""

    reviewer_identity: str
    blast_class: str
    gh_verify_result: str
    ticket_id: int


def _makers_of(target: PrRef) -> frozenset[str]:
    """Who ran work on the delivery tickets of *slug*#*pr_id*: their tasks' sessions and their phase-visit stamps."""
    tickets = list(PullRequest.objects.of_request(target).values_list("ticket_id", flat=True))
    work = Task.objects.filter(ticket_id__in=tickets).exclude(phase__in=VERDICT_REVIEW_PHASES)
    names = {task.session.recording_identity() for task in work.select_related("session")}
    for session in Session.objects.filter(ticket_id__in=tickets):
        names |= {
            str(visit.get("agent_id", ""))
            for phase, visit in (session.phase_visits or {}).items()
            if phase not in VERDICT_REVIEW_PHASES
        }
    return frozenset(normalize_reviewer_identity(name) for name in names if name)


def maker_refusal(caller: str, *, slug: str, pr_id: int, target: PrRef | None = None) -> str:
    """Why *caller* may not attest *slug*#*pr_id*, else ``""``: unidentified, a maker role, or it ran the work."""
    identity = normalize_reviewer_identity(caller)
    if not identity:
        return "the caller is not identified, so it cannot attest a review"
    if is_non_reviewer_role(identity):
        return f"{caller} is a maker or loop role, and a maker never attests its own change"
    if identity in _makers_of(target or PrRef(slug, pr_id, host_kind="")):
        return f"{caller} ran work on {slug}#{pr_id}, so it cannot attest it"
    return ""


def approval_refusal(caller: str, *, target: PrRef, author: str, forge_login: str = "") -> str:
    """Why *caller* may not approve *target* whose forge author is *author*, else an empty string."""
    if refusal := maker_refusal(caller, slug=target.slug, pr_id=target.pr_id, target=target):
        return refusal
    if not author:
        return f"the author of {target.slug}#{target.pr_id} could not be read from the forge"
    forge_names = {name.casefold() for name in (caller, caller.rpartition(":")[2], forge_login) if name}
    if author_is_self(author.casefold(), current_user="", self_identities=forge_names):
        return f"{caller} authored {target.slug}#{target.pr_id}, so it cannot approve it"
    return ""


def clear_basis(caller: str, *, slug: str, pr_id: int, reviewed_sha: str) -> ClearBasis:
    """The CLEAR fields of the merge-safe verdict a different reviewer recorded at *reviewed_sha*.

    Raises :class:`ClearIssuanceError` naming the rule when the caller may not attest, a hold stands, no such verdict
    exists, or the change is a substrate one (its human authorization is recorded on the CLI, never over MCP).
    """
    if refusal := maker_refusal(caller, slug=slug, pr_id=pr_id):
        raise ClearIssuanceError(refusal)
    head = reviewed_sha.strip().lower()
    if hold := ReviewVerdict.objects.standing_hold_remedy_at(slug=slug, pr_id=pr_id, head_sha=head):
        raise ClearIssuanceError(hold)
    for verdict in ReviewVerdict.objects.verdicts_at(slug=slug, pr_id=pr_id, head_sha=head):
        if verdict.is_merge_safe() and not reviewer_independence_refusal(verdict.reviewer_identity, executor=caller):
            if verdict.blast_class == MergeClear.BlastClass.SUBSTRATE:
                msg = f"{slug}#{pr_id} is a substrate change: its human authorization is recorded on the CLI"
                raise ClearIssuanceError(msg)
            return ClearBasis(
                verdict.reviewer_identity,
                verdict.blast_class,
                verdict.gh_verify_result,
                verdict.ticket.pk if verdict.ticket else 0,
            )
    msg = f"no merge-safe review by another reviewer is recorded at {head[:12] or 'that head'} of {slug}#{pr_id}"
    raise ClearIssuanceError(msg)
