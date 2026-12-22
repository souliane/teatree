"""The look every push of a branch takes before it leaves and after it landed, whoever calls ``push_branch``.

The commits are scanned by gitleaks, and a CI definition change is asked about: pushed without a pipeline,
or, where the branch's merge request is already open, held back until an admin approves exactly that content. A push
that may carry such a change gets one proof the git guard accepts for exactly that ref and commit. A fast-forward of a
branch an earlier namespace named gets its own proof, bound to the project as well, while the forge confirms the branch
the source of its ticket's open merge request there. Once that merge request is open, a head the ticket's own review
did not pass waits for it (``open_request_review``).
"""

import logging
from dataclasses import replace

from teatree.agent_sandbox import credential_scan, push_gates
from teatree.agent_sandbox.push_address import judged_address
from teatree.agent_sandbox.push_gates import gate_hooks_verdict, refuse_ungated_push
from teatree.core.forge_push_refs import BranchRef, local_tip
from teatree.core.forge_push_verdict import PushFailure, PushVerdict
from teatree.core.models import Ticket
from teatree.core.models.ticket_checkouts import has_open_merge_request
from teatree.core.review.approved_head import APPROVAL_UNREAD, HEAD_UNREAD, NOTHING_TO_PUSH, QUEUE_UNREAD
from teatree.deploy_roles import in_control_plane
from teatree.forge_client.carried_branch_read import CarriedBranchUnreadError
from teatree.forge_writer.rules.push_arguments import ref_refusal, rescue_refs
from teatree.hooks import push_proof
from teatree.hooks.push_options import CI_SKIP_OPTION
from teatree.hooks.pushed_text import marker_refusal
from teatree.started_tickets import ci_definition
from teatree.started_tickets.carried_proof import leave_carried_proof
from teatree.started_tickets.factory_branch import carried_address, checkout_row, ruled_push_address
from teatree.started_tickets.open_request_review import REVIEW_FIRST, review_verdict
from teatree.utils.git_forge import ForgeGit
from teatree.utils.run import CommandFailedError

__all__ = [
    "ci_definition_pending",
    "ci_definition_verdict",
    "gate_hooks_verdict",
    "judged_address",
    "looked_at",
    "push_landed",
    "push_verdict",
    "refuse_ungated_push",
]
PASSED = PushVerdict(PushFailure.NONE, "")
WAITING = "an admin is asked about the CI definition change before this branch's open merge request carries it"
UNOWNED = "the branch changes the CI definition and no ticket owns it, so nobody can be asked: adopt it onto a ticket"
#: How the refusals that wait on an answer or an owner begin, which no repair of the commits lifts.
WAITS = (WAITING, UNOWNED, REVIEW_FIRST, NOTHING_TO_PUSH, APPROVAL_UNREAD, QUEUE_UNREAD, HEAD_UNREAD)
logger = logging.getLogger(__name__)


def _ticket_of(repo: str, branch: str) -> Ticket | None:
    row = checkout_row(repo, branch)
    return None if row is None else row.ticket


def _carried(repo: str, branch: BranchRef, *, forge: ForgeGit) -> str:
    """``host/project`` whose open merge request has this branch outside the namespace as its source, else ``""``."""
    if not ref_refusal(branch.qualified) or (row := checkout_row(repo, branch.name)) is None:
        return ""
    address = ruled_push_address(forge, row)
    return carried_address(row, address) if address is not None else ""


def push_verdict(repo: str, *, branch: BranchRef, forge: ForgeGit, gates_waived: bool = False) -> PushVerdict:
    """*forge* is the push's own, bound to its judged address; a passed verdict carries the forge's word to the look."""
    if (held := review_verdict(repo, branch)) is not None:
        return held
    try:
        address = _carried(repo, branch, forge=forge)
    except CarriedBranchUnreadError as unread:
        return PushVerdict(PushFailure.UNVERIFIABLE, str(unread))
    carried = frozenset({branch.qualified}) if address else frozenset()
    verdict = push_gates.sandbox_push_verdict(forge=forge, branch=branch, gates_waived=gates_waived, carried=carried)
    if verdict is not None and verdict.failure:
        return verdict
    return replace(PASSED if verdict is None else replace(verdict, hooks_judged_elsewhere=True), carried=address)


def _credential_verdict(repo: str, sha: str, forge: ForgeGit | None) -> PushVerdict:
    try:
        leaking = credential_scan.credential_file(repo, sha, forge=forge)
        marked = credential_scan.marked_file(repo, sha, forge=forge)
    except (CommandFailedError, credential_scan.ScanFailedError) as exc:
        return PushVerdict(PushFailure.GATE_REFUSED, f"the commits could not be scanned by gitleaks: {exc}")
    if leaking:
        return PushVerdict(PushFailure.GATE_REFUSED, f"gitleaks reports a finding in {leaking}, so nothing was pushed")
    if marked:
        marker = marker_refusal(marked)
        return PushVerdict(PushFailure.GATE_REFUSED, f"{marker}, so nothing was pushed: {credential_scan.RULES_ROUTE}")
    return PASSED


def _proved(branch: BranchRef, sha: str, *, ci_skip: bool) -> PushVerdict:
    try:
        push_proof.mint(push_proof.account_home(), ref=branch.qualified, sha=sha, ci_skip=ci_skip)
    except OSError:
        logger.exception("No proof could be left for the git guard, so it will refuse %s", branch.name)
    return PushVerdict(PushFailure.NONE, "", push_option=CI_SKIP_OPTION if ci_skip else "")


def _ci_definition_verdict(repo: str, branch: BranchRef, sha: str, forge: ForgeGit | None) -> PushVerdict:
    findings = ci_definition.findings_of(repo, sha, forge=forge)
    if not ci_definition.needs_an_answer(findings):
        return PASSED
    if (ticket := _ticket_of(repo, branch.name)) is None:
        if branch.qualified.startswith(rescue_refs()):
            return _proved(branch, sha, ci_skip=True)
        return PushVerdict(PushFailure.GATE_REFUSED, UNOWNED)
    if ci_definition.approved(ticket, branch.name, findings, sha):
        return _proved(branch, sha, ci_skip=False)
    ci_definition.record(ticket, path=repo, branch=branch.name, sha=sha, findings=findings)
    if has_open_merge_request(ticket):
        return PushVerdict(PushFailure.GATE_REFUSED, WAITING)
    return _proved(branch, sha, ci_skip=True)


def ci_definition_verdict(forge: ForgeGit, branch: BranchRef) -> PushVerdict:
    return _ci_definition_verdict(forge.checkout, branch, branch.commit, forge)


def looked_at(
    repo: str, branch: BranchRef, *, forge: ForgeGit | None = None, gated: PushVerdict = PASSED
) -> PushVerdict:
    """*forge* is the push's own, bound to its judged address; without one the checkout's remote is read.

    *gated* is the gate's verdict on the same push, whose carried key alone leaves a carried proof.
    """
    if not (sha := local_tip(repo=repo, ref=branch.source)):
        return PASSED
    # In the control plane the image's own scan of the pushed range has already passed.
    verdict = PASSED if in_control_plane() else _credential_verdict(repo, sha, forge)
    if not verdict.failure and gated.carried:
        leave_carried_proof(gated.carried, branch, sha)
    return verdict


def ci_definition_pending(repo: str, branch: str, sha: str) -> str:
    """Why a merge request of *branch* at *sha* must not open on its own; ``""`` when nothing holds it or approved."""
    findings = ci_definition.findings_of(repo, sha)
    if not ci_definition.needs_an_answer(findings):
        return ""
    ticket = _ticket_of(repo, branch)
    if ticket is not None and ci_definition.approved(ticket, branch, findings, sha):
        return ""
    return "; ".join(findings.lines())


def push_landed(repo: str, *, branch: BranchRef, sha: str) -> None:
    """A branch whose head no longer changes the CI definition has its hold, record and open cards released."""
    try:
        ticket = _ticket_of(repo, branch.name)
        holding = ticket is not None and branch.name in ci_definition.held(ticket)
        if ticket is not None and holding and not ci_definition.needs_an_answer(ci_definition.findings_of(repo, sha)):
            ci_definition.release(ticket, branch.name, stale_cards=True)
    except Exception:
        logger.exception("Releasing the CI definition hold of %s after its push failed", branch.name)
