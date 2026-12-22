"""Cross-repo integration-review DoD gate on ``mark_delivered``.

Per-PR cold review does not cover the seam between repos: a producer/consumer contract
change split across them is reviewed only when the *combined* changeset is. When a
ticket's ``repos`` name ≥ 2 distinct repos, ``mark_delivered`` (RETRO_RECORDED ->
DELIVERED — the "done"/close transition) refuses unless an integration-review
:class:`~teatree.core.models.review_evidence.ReviewEvidence` row covers every repo in
the combined changeset. A single-repo ticket has no seam, so the gate never fires for it
— it can never block existing single-repo work.

``ticket.extra['integration_review_override']`` with a
non-empty ``reason`` is the audited escape hatch so a legitimately-exempt ticket
is never hard-trapped, mirroring
:mod:`teatree.core.gates.fix_dod_gate`. The gate is a pure function over durable
state; on a block it raises :class:`IntegrationReviewError` so the transition
caller's outer atomic rolls the advance back and the FSM stays put.
"""

import logging
from typing import TYPE_CHECKING

from teatree.core.gates.merge_evidence_gate import audit_pr_ref, landed_audits
from teatree.core.modelkit.gate_registry import register_gate
from teatree.core.modelkit.project_repo_identity import ProjectRepoIdentity, project_repo_identity_for_ticket
from teatree.core.models import ReviewEvidence
from teatree.core.models.errors import InvalidTransitionError
from teatree.core.models.merge_clear import is_commit_sha

if TYPE_CHECKING:
    from teatree.core.models.ticket import Ticket

logger = logging.getLogger(__name__)

_MIN_CROSS_REPO = 2
INCOMPLETE_INTEGRATION_REVIEW = "integration review recording refused: review the combined changeset"


class IntegrationReviewError(InvalidTransitionError):
    """A ≥ 2-repo ticket close was refused: no integration review of the combined changeset.

    A subclass of :class:`InvalidTransitionError` (sibling of
    :class:`~teatree.core.gates.fix_dod_gate.FixRecordDodError`) so the caller's
    outer atomic rolls the close advance back and the FSM stays put. The message
    names the record-evidence command and the override escape hatch.
    """


def distinct_repos(ticket: "Ticket") -> list[str]:
    """The ticket's distinct, non-blank repo identifiers, first-seen order."""
    raw_repos = ProjectRepoIdentity({}).distinct(ticket.repos)
    return project_repo_identity_for_ticket(ticket).distinct(raw_repos) if raw_repos else raw_repos


def integration_review_repos(ticket: "Ticket") -> list[str]:
    """The repos a ≥ 2-repo ticket's integration review names, spelled as they are compared; none for one repo."""
    repos = distinct_repos(ticket)
    if len(repos) < _MIN_CROSS_REPO:
        return []
    identity = project_repo_identity_for_ticket(ticket)
    return [identity.canonical(repo) for repo in repos]


def integration_review_refusal(ticket: "Ticket", returned: object, reviewed_heads: object) -> str:
    """Why a merge_safe review's ``integration_review`` cannot be recorded for *ticket*, naming what it left out.

    The head reviewed in each repo is the review's own ``reviewed_heads``, the one field a verdict names it in.
    """
    repos = distinct_repos(ticket)
    if len(repos) < _MIN_CROSS_REPO:
        return ""
    covered = returned.get("repos") if isinstance(returned, dict) else None
    named = covered if isinstance(covered, list) and all(isinstance(repo, str) for repo in covered) else []
    heads = reviewed_heads if isinstance(reviewed_heads, dict) else {}
    identity = project_repo_identity_for_ticket(ticket)
    reviewed = {identity.canonical(str(repo)) for repo, sha in heads.items() if is_commit_sha(str(sha))}
    gaps = [
        f"{what}: {', '.join(repos_missing)}"
        for what, repos_missing in (
            ("left out", identity.uncovered(repos, named)),
            ("no full head SHA", identity.uncovered(repos, reviewed)),
        )
        if repos_missing
    ]
    if not gaps:
        return ""
    return (
        f"{INCOMPLETE_INTEGRATION_REVIEW}, return every ticket repo in "
        f"integration_review.repos and the full head reviewed in each in review_verdict.reviewed_heads; "
        f"{'; '.join(gaps)}"
    )


def current_heads(ticket: "Ticket") -> dict[str, str]:
    """The head each of the ticket's landed merges was authorised at, by the repo the merge gate reads for it."""
    return {audit_pr_ref(audit).slug: audit.clear.reviewed_sha for audit in reversed(landed_audits(ticket))}


def override_reason(ticket: "Ticket") -> str:
    """The recorded escape-hatch reason, or ``""`` when no override is set."""
    override = (ticket.extra or {}).get("integration_review_override") or {}
    return str(override.get("reason", "")).strip()


def check_integration_review(ticket: "Ticket") -> None:
    """Refuse the close transition when a ≥ 2-repo ticket lacks an integration review.

    Order of short-circuits (cheapest, most-permissive first):

    1. Fewer than 2 distinct repos → pass (no cross-repo seam to review).
    2. A recorded override reason → pass (logged for audit).
    3. The newest integration-review artifact passed, covers every repo, and saw each one's current head → pass.
    4. Otherwise → raise :class:`IntegrationReviewError`.
    """
    repos = distinct_repos(ticket)
    if len(repos) < _MIN_CROSS_REPO:
        return
    reason = override_reason(ticket)
    if reason:
        logger.info("Integration-review gate overridden for ticket %s: %s", ticket.pk, reason)
        return

    if ReviewEvidence.objects.has_integration_review_covering(ticket, repos, current_heads=current_heads(ticket)):
        return
    msg = (
        f"Refusing to close ticket {ticket} — it touches {len(repos)} repos ({', '.join(repos)}) so its "
        f"Definition of Done requires a passing integration review of the COMBINED changeset at the head each "
        f"repo merged at, and the newest one recorded is not that. Per-repo review does not cover the cross-repo "
        f"seam. Record it with "
        f"`t3 <overlay> review record-evidence {ticket.pk} --kind integration_review --reviewer <id> "
        f"--verdict <pass|hold> --head-sha <full-40-char-sha> "
        f"--repos {','.join(repos)} --heads {','.join(f'{repo}=<full-40-char-sha>' for repo in repos)}`. "
        f"If genuinely exempt, record an override: "
        f"`t3 <overlay> ticket integration-review-override {ticket.pk} --reason '<why>'`."
    )
    raise IntegrationReviewError(msg)


register_gate("integration_review", check_integration_review)
