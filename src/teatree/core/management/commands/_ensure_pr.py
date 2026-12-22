"""Orphan-branch PR creation with the pre-push-deadlock deferral.

Split out of ``pr.py`` (same sibling-module pattern as ``_ship.fsm``) so
``pr.py`` stays within the module-health LOC budget and the "create the PR
for an orphan branch, or defer when the remote ref is not yet current"
concern is named by its own file.

``ensure-pr`` runs inside the git PRE-push hook. When the remote
branch ref already exists at an older base (``classify_branch`` ⇒
PUSHED_ORPHAN, not UNPUSHED_ORPHAN), the create fails "No commits
between main and <branch>" because THIS push has not updated the remote
yet. Hard-failing there aborts the very push that would make the PR
creatable — a permanent deadlock. That specific failure is therefore
deferred exactly like the documented first-push UNPUSHED_ORPHAN case.

Both deferrals are an OBLIGATION, not a skip: git has no client-side
post-push hook, so a deferral that merely exits 0 is never re-run and the
branch ships with no PR. Each one owes a
:class:`~teatree.core.models.pending_pull_request.PendingPullRequest` row
that the dispatch loop drains and ``t3 doctor check`` ages into a FAIL. Any
other create failure is a real error and surfaces.
"""

import logging
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from teatree.core.authoring_credential import unapprovable_author_refusal, unresolvable_author_refusal
from teatree.core.backend_factory import code_host_for_repo_from_overlay
from teatree.core.backend_protocols import BackendResolutionError, CodeHostBackend, PullRequestSpec
from teatree.core.gates.architecture_precheck_gate import warn_if_precheck_incomplete
from teatree.core.gates.debt_delta_gate import evaluate_ship_diff_gates
from teatree.core.gates.open_questions_gate import warn_if_open_questions_missing, warn_if_owner_ratification_unbacked
from teatree.core.gates.orphan_guard import BranchReport, BranchStatus
from teatree.core.gates.pr_budget_gate import PrBudgetExceededError, check_pr_budget
from teatree.core.gates.pr_creation_refusal import (
    pr_creation_refusal,
    pr_findings_refusal,
    pr_text_refusal,
    seed_rules_rubric_row,
)
from teatree.core.intake.repo_scope import RepoIdentity
from teatree.core.intake.rubric_from_issue import seed_rubric_notice
from teatree.core.management.commands._ensure_pr_result import (
    AUTHOR_UNRESOLVABLE_DEFERRAL,
    EMPTY_DELTA_SKIP,
    PR_UNKNOWN_DEFERRAL,
    PRE_PUSH_RACE_DEFERRAL,
    REASON_MAX,
    REMOTE_UNKNOWN_DEFERRAL,
    UNPUSHED_DEFERRAL,
    EnsurePrResult,
)
from teatree.core.management.commands._ensure_pr_self_review import (
    adopt_ticketless_branch,
    branch_tip,
    owed_self_review,
)
from teatree.core.management.commands._pr_obligation import discharge_if_settled, owe_pr, owe_refused_pr
from teatree.core.merge.pr_assignee import overlay_pr_labels, pr_reviewers_for_remote, resolve_pr_assignee
from teatree.core.merge.pr_create_verify import verify_pr_exists
from teatree.core.merge.pr_url_record import forge_pr_url, record_pr_url
from teatree.core.overlay_loader import get_overlay, get_overlay_for_ticket
from teatree.core.push.opening_wait import opening_wait
from teatree.core.push.pr_withheld import HELD_MERGE_REQUEST
from teatree.core.review.mr_text import MrText, TextRequest, hook_text
from teatree.core.review.mr_text_record import SentText
from teatree.core.review.pushed_head_look import on_no_delivery_ticket
from teatree.core.review.self_review_note import publish_after_open
from teatree.core.worktree.branch_owner import BranchOwnership, ticket_owning_pr_branch
from teatree.core.worktree.docs_refresh_publication import publication_refusal
from teatree.core.worktree.target_branch import resolve_pr_target_branch
from teatree.quality.docs_scope import DOCS_REFRESH_BRANCH_PREFIX
from teatree.utils import git, git_remote
from teatree.utils.run import CommandFailedError

if TYPE_CHECKING:
    from teatree.core.management.commands._ensure_pr_destination import PrPublication
    from teatree.core.models import Ticket
    from teatree.core.overlay import OverlayBase
    from teatree.types import RawAPIDict

logger = logging.getLogger(__name__)


def defer_unpushed_pr(
    repo_path: str, branch_name: str, *, review_destination: str = "", owning_ticket: "Ticket | None" = None
) -> EnsurePrResult:
    """Owe the PR for a branch git has not put on the remote yet (the FIRST push)."""
    text, _, _ = _generated_pr_text(repo_path, branch_name, owning_ticket=owning_ticket)
    remote = review_destination or git.remote_url(repo=repo_path)
    if refusal := pr_text_refusal(title=text.title, description=text.description):
        return owe_refused_pr(repo_path, branch_name, refusal, review_destination=review_destination)
    if refusal := pr_findings_refusal(title=text.title, description=text.description, remote=remote):
        return EnsurePrResult(branch=branch_name, error=refusal)
    return owe_pr(repo_path, branch_name, reason=UNPUSHED_DEFERRAL, review_destination=review_destination)


def defer_unreadable_pr_state(repo_path: str, branch_name: str) -> EnsurePrResult:
    """Owe the PR for a branch whose open-PR state the forge would not report.

    Creating on a can't-tell probe would fail on a branch whose PR already exists
    (``already exists``), and the hook would abort the push. Deferring keeps the push
    moving, and the obligation — not a bare exit 0 — is what stops the branch from
    shipping with no PR when the forge really was silent.
    """
    return owe_pr(repo_path, branch_name, reason=PR_UNKNOWN_DEFERRAL)


def defer_unreadable_remote(repo_path: str, branch_name: str) -> EnsurePrResult:
    """Owe the PR for an orphan whose ``origin`` would not say whether it holds the branch.

    Not an error: a push can still land through a distinct ``pushurl`` or past a
    transient refusal, and an error owes nothing, so the branch would ship with no PR.
    """
    return owe_pr(repo_path, branch_name, reason=REMOTE_UNKNOWN_DEFERRAL)


_DEFERRALS: dict[BranchStatus, Callable[[str, str], EnsurePrResult]] = {
    BranchStatus.UNPUSHED_ORPHAN: defer_unpushed_pr,
    BranchStatus.PR_UNKNOWN: defer_unreadable_pr_state,
    BranchStatus.REMOTE_UNKNOWN: defer_unreadable_remote,
}


def skip_for_classified(report: BranchReport, repo_path: str, branch_name: str) -> EnsurePrResult | None:
    """The answer a classification already carries, or ``None`` when a PR must be created.

    A pure mapping over the classification — every branch state but
    ``PUSHED_ORPHAN`` carries its own answer, and only that one is work.
    """
    if report.status is BranchStatus.SYNCED:
        return EnsurePrResult(skipped="branch synced to default branch", branch=branch_name)
    if report.status in {BranchStatus.EMPTY_DELTA, BranchStatus.BRANCH_MISSING}:
        reason = (
            EMPTY_DELTA_SKIP if report.status is BranchStatus.EMPTY_DELTA else f"branch ref {branch_name!r} is missing"
        )
        return EnsurePrResult(skipped=reason, branch=branch_name)
    if report.status is BranchStatus.OPEN_PR:
        return EnsurePrResult(skipped="open PR exists", branch=branch_name, url=report.open_pr_url)
    defer = _DEFERRALS.get(report.status)
    return defer(repo_path, branch_name) if defer is not None else None


def settle_classified_pr(report: BranchReport, repo_path: str, branch: str) -> EnsurePrResult:
    result = skip_for_classified(report, repo_path, branch) or create_or_defer_pr(repo_path, branch)
    return discharge_if_settled(repo_path, branch, result)


def settle_published_pr(publication: "PrPublication", *, existing_only: bool = False) -> EnsurePrResult:
    branch, host = publication.branch, publication.host
    if refusal := publication.ref_refusal():
        return EnsurePrResult(branch=branch, error=refusal)
    url = host.fetch_open_pr_url_for_branch(repo=publication.slug, branch=branch)
    if url is None:
        return EnsurePrResult(branch=branch, error=PR_UNKNOWN_DEFERRAL)
    if not url:
        if existing_only:
            return EnsurePrResult(branch=branch, error="No open review pull request could be recovered.")
        if refusal := publication.checkout_refusal():
            return EnsurePrResult(branch=branch, error=refusal)
        return create_or_defer_pr(publication.repo_path, branch, publication=publication)
    result = _verified_pr_result(host, url, branch, publication=publication)
    _record_verified_url(publication.ticket, result, branch)
    return result


def _ticket_for_branch(branch_name: str, repo_path: str = ".") -> "Ticket | None":
    """Return the owning ``Ticket`` for an orphan-branch PR, via the branch's ``Worktree`` row.

    The orphan path runs inside the git pre-push hook with no ticket handle;
    the live ticket owning *branch_name* in *repo_path*'s repo names it
    (:func:`ticket_owning_pr_branch`). Only a confirmed owner is used to compose the request.
    """
    return ticket_owning_pr_branch(branch_name, repository=RepoIdentity.from_remote(git.remote_url(repo=repo_path)))


def _owning_ticket_pre_create_gate(
    owning_ticket: "Ticket | None",
    repo_slug: str,
    repo_path: str,
    branch_name: str,
    host: CodeHostBackend,
) -> EnsurePrResult | None:
    """Refuse the orphan-branch PR-create when the owning ticket's gates say so.

    The per-(repo, ticket) open-PR budget, the net-new tech-debt
    check, and the fleet-safety Stage 2 fence (the create is an
    outward write, so refuse it when the claim was stolen or is unconfirmable).
    All inert at their neutral/DARK/kill-switch-off defaults; a genuinely orphan
    branch (no owning ticket) has no scope for those, but the guard-rail ratchet needs
    no ticket, so it still runs.
    """
    if owning_ticket is None:
        orphan_error = evaluate_ship_diff_gates(None, repo_path)
        return None if orphan_error is None else EnsurePrResult(branch=branch_name, error=orphan_error)
    try:
        # Stage 3: `host` is the repo's resolved code host, so the budget
        # check sees a sibling fleet instance's live forge PR too.
        check_pr_budget(owning_ticket, repo_slug, host=host)
    except PrBudgetExceededError as exc:
        return EnsurePrResult(branch=branch_name, error=str(exc))
    debt_error = evaluate_ship_diff_gates(owning_ticket, repo_path)
    if debt_error is not None:
        return EnsurePrResult(branch=branch_name, error=debt_error)
    from teatree.core.fleet import wire

    loss = wire.ticket_claim_loss(owning_ticket, repo_path)
    if loss is None:
        return None
    return EnsurePrResult(
        branch=branch_name,
        error=f"fleet claim for {owning_ticket.issue_url or branch_name} — refusing to open a PR: {loss}",
    )


def _self_review_deferral(
    owning_ticket: "Ticket | None", repo_path: str, branch_name: str, repo_slug: str = ""
) -> EnsurePrResult | None:
    """Owe the MR until a merge_safe self-review judged this repo's branch tip."""
    if owning_ticket is None or on_no_delivery_ticket(owning_ticket):
        # The one allowed exception to "self-review before the MR opens": no delivery ticket owns this branch,
        # so no reviewer can be asked for it before its MR exists, and a missing reviewer never refuses that MR.
        # The branch lands on its own ticket right after the MR opens, where its review is queued and noted.
        return None
    owed = owed_self_review(owning_ticket, repo_path, branch_name, repo_slug)
    return owe_pr(repo_path, branch_name, reason=owed[:REASON_MAX]) if owed else None


def _named_author_refusal(repo_path: str, branch_name: str) -> str:
    """The named declared-author cause behind a forge host that would not build, or ``""``.

    The overlay is resolved from the branch's ticket so a repo a NON-ambient overlay declares
    still reports its own declared author rather than the ambient overlay's.

    Never raises: this runs inside the git pre-push hook, where an exception aborts the push
    itself, so an unreadable ticket or overlay registry degrades to ``""``.
    """
    try:
        owning_ticket = _ticket_for_branch(branch_name, repo_path)
        overlay = get_overlay_for_ticket(owning_ticket) if owning_ticket is not None else get_overlay()
    except Exception:  # noqa: BLE001 — a pre-push hook must never raise; degrade to the generic message.
        logger.warning("could not resolve the overlay owning %s — leaving the generic no-host message", branch_name)
        return ""
    return unresolvable_author_refusal(repo_path, overlay_config=overlay.config)


def _no_host_error(repo_path: str, branch_name: str) -> str:
    return _named_author_refusal(repo_path, branch_name) or "no code host configured"


def _unresolved_host_result(repo_path: str, branch_name: str, *, generic: str) -> EnsurePrResult:
    refusal = _named_author_refusal(repo_path, branch_name)
    if not refusal:
        return EnsurePrResult(error=generic)
    owed = owe_pr(repo_path, branch_name, reason=AUTHOR_UNRESOLVABLE_DEFERRAL)
    owed["error"] = refusal
    return owed


def _generated_pr_text(
    repo_path: str, branch_name: str, *, owning_ticket: "Ticket | None" = None
) -> tuple[MrText, "Ticket | None", "OverlayBase"]:
    owning_ticket = owning_ticket or _ticket_for_branch(branch_name, repo_path)
    request = TextRequest.of(repo_path, branch_name, owning_ticket, opening=True)
    text = hook_text(request)
    warn_if_open_questions_missing(text.description)
    warn_if_owner_ratification_unbacked(text.description)
    warn_if_precheck_incomplete(text.description)
    return text, owning_ticket, request.overlay


def refresh_scope_error(
    repo_path: str, branch_name: str, *, host: CodeHostBackend | None = None
) -> EnsurePrResult | None:
    if not branch_name.startswith(DOCS_REFRESH_BRANCH_PREFIX):
        return None
    try:
        resolved_host = host if host is not None else code_host_for_repo_from_overlay(repo_path)
    except BackendResolutionError as exc:
        return EnsurePrResult(error=f"Documentation refresh held: {exc}", branch=branch_name)
    reason = publication_refusal(Path(repo_path), branch_name, host=resolved_host)
    return EnsurePrResult(error=reason, branch=branch_name) if reason else None


def create_or_defer_pr(
    repo_path: str, branch_name: str, *, publication: "PrPublication | None" = None
) -> EnsurePrResult:
    """Build the PR spec from the branch's own commit and create it, or defer.

    The "no commits between" create failure is the pre-push stale-remote
    race (the remote ref still lags this in-flight push); deferring it lets
    the push proceed so the post-push ``ensure-pr`` opens the PR. Every
    other create failure is real and re-raised.
    """
    if refusal := refresh_scope_error(repo_path, branch_name):
        return refusal
    # Resolve the forge from the branch's repo origin host, not by token-presence precedence.
    try:
        host = publication.host if publication is not None else code_host_for_repo_from_overlay(repo_path)
    except BackendResolutionError as exc:
        return _unresolved_host_result(repo_path, branch_name, generic=str(exc))
    if host is None:
        return EnsurePrResult(error=_no_host_error(repo_path, branch_name))
    # An MR its own author cannot approve is refused before it exists: afterwards the only remedy
    # is to close it and open another under the right identity.
    remote = publication.address.url if publication is not None else git.remote_url(repo=repo_path)
    if refusal := unapprovable_author_refusal(host, remote):
        return EnsurePrResult(error=refusal)

    text, owning_ticket, overlay = _generated_pr_text(
        repo_path, branch_name, owning_ticket=publication.ticket if publication is not None else None
    )
    description = seed_rubric_notice(host, owning_ticket, text.description)

    repo_slug = git_remote.slug_from_remote(remote)
    assignee = resolve_pr_assignee(host, repo=repo_slug)

    spec = PullRequestSpec(
        repo=repo_path,
        branch=branch_name,
        title=text.title,
        description=description,
        target_branch=resolve_pr_target_branch(owning_ticket, repo_slug=repo_slug),
        labels=overlay_pr_labels(overlay),
        assignee=assignee,
        reviewers=pr_reviewers_for_remote(overlay, remote),
        draft=branch_name.startswith(DOCS_REFRESH_BRANCH_PREFIX),
    )
    seed_rules_rubric_row(owning_ticket, spec)

    # Refuse before opening when the ticket is already at its
    # per-repo open-PR budget, or when the branch introduces unwaived net-new tech
    # debt. Both inert at their DARK/neutral defaults; a genuinely orphan branch (no
    # owning ticket) has no budget/plan scope, so the checks are skipped.
    gate_error = _owning_ticket_pre_create_gate(
        owning_ticket, repo_slug, repo_path, branch_name, host
    ) or _self_review_deferral(owning_ticket, repo_path, branch_name, repo_slug)
    if gate_error is not None:
        return gate_error

    opened = _open_pr(host, spec, remote=remote, owning_ticket=owning_ticket, publication=publication)
    if owning_ticket is not None and opened.get("url") and not opened.get("error"):
        SentText(frozenset(text.paths), spec.description).record(owning_ticket, branch_name)
    return opened


def _open_pr(
    host: CodeHostBackend,
    spec: PullRequestSpec,
    *,
    remote: str,
    owning_ticket: "Ticket | None",
    publication: "PrPublication | None" = None,
) -> EnsurePrResult:
    if scope_error := refresh_scope_error(spec.repo, spec.branch, host=host):
        return scope_error
    if refusal := pr_text_refusal(title=spec.title, description=spec.description):
        return owe_refused_pr(spec.repo, spec.branch, refusal)
    try:
        result = create_verified_pr(host, spec, remote=remote, publication=publication)
    except CommandFailedError as exc:
        if "no commits between" in (exc.stderr or str(exc)).lower():
            return owe_pr(spec.repo, spec.branch, reason=PRE_PUSH_RACE_DEFERRAL, spec=spec)
        raise
    if (waiting := result.get("skipped", "")).startswith(HELD_MERGE_REQUEST):
        return owe_pr(spec.repo, spec.branch, reason=waiting, spec=spec)
    url = result.get("url")
    note_ticket = owning_ticket or (adopt_ticketless_branch(spec.repo, spec.branch) if url else None)
    _record_verified_url(note_ticket, result, spec.branch)
    if note_ticket is not None and url:
        # The hook runs before the push lands: the forge may still show an older head than the tip being pushed.
        pushed_sha = publication.sha if publication is not None else branch_tip(spec.repo, spec.branch)
        publish_after_open(int(note_ticket.pk), pushed_heads={str(url): pushed_sha})
    return result


def create_verified_pr(
    host: CodeHostBackend, spec: PullRequestSpec, *, remote: str, publication: "PrPublication | None" = None
) -> EnsurePrResult:
    """The one forge create every ``ensure-pr`` route goes through; a forge failure is raised as given."""
    if refusal := pr_creation_refusal(spec, remote=remote):
        return EnsurePrResult(error=refusal)
    ownership = (
        BranchOwnership(ticket=publication.ticket)
        if publication is not None
        else BranchOwnership.resolve(spec.branch, repository=RepoIdentity.from_remote(remote))
    )
    if wait := opening_wait(ownership):
        return EnsurePrResult(skipped=f"{HELD_MERGE_REQUEST}{wait}", branch=spec.branch)
    if publication is not None:
        if refusal := publication.ref_refusal():
            return EnsurePrResult(branch=spec.branch, error=refusal)
        spec = replace(spec, repo=publication.slug)
    return _verified_pr_result(host, host.create_pr(spec), spec.branch, publication=publication)


def _record_verified_url(ticket: "Ticket | None", result: EnsurePrResult, branch_name: str) -> None:
    """Put a hook-opened PR on the ticket's record, so a post-push refusal reconciles.

    This runs inside the git PRE-push hook, so by the time a ship's own post-push
    refusal fires — the fleet-claim fence, or its PR-open half's no-URL /
    wrong-slug / 404 returns — this PR is already live on the forge. Recorded, the
    next attempt adopts it (``adopt_recorded_pr_url``) rather than retrying
    into ``already exists``. A genuinely orphan branch has no ticket to record on.
    """
    url = result.get("url") or ""
    if ticket is None or not url:
        return
    record_pr_url(ticket, url, branch_name)


def _verified_pr_result(
    host: CodeHostBackend, raw: "RawAPIDict | str", branch_name: str, *, publication: "PrPublication | None" = None
) -> EnsurePrResult:
    """Turn a ``create_pr`` payload, or a recovered URL, into a result, verifying the URL is a live PR.

    An empty / non-URL payload surfaces as ``error`` so the orphan-branch path never silently advances with no PR.
    A well-formed URL is not proof — re-read it; a 404 means the create silently no-op'd.
    """
    url = raw if isinstance(raw, str) else forge_pr_url(raw)
    if not url.startswith(("http://", "https://")):
        keys = [] if isinstance(raw, str) else sorted(raw.keys())
        return EnsurePrResult(
            branch=branch_name,
            error=f"host.create_pr returned no PR url (got {url!r}; payload keys={keys!r})",
        )
    if publication is not None and not publication.verifies_pr(url):
        return EnsurePrResult(
            branch=branch_name,
            error="The review pull request could not be verified at the expected repository and commit.",
        )
    verified = verify_pr_exists(host, url)
    if not verified.is_open:
        return EnsurePrResult(branch=branch_name, error=verified.open_refusal(url))
    result = EnsurePrResult(branch=branch_name, url=url)
    if publication is not None:
        result["pushed_sha"] = publication.sha
    return result
