"""Pre-ship gate helpers, extracted from ``pr.py`` by concern.

The ``pr create`` command runs a sequence of deterministic gates before it
advances the FSM to PR_OPENED: branch-currency conflict prediction, the
phase/shipping gate, the overlay-scoped close-keyword gates,
the visual-QA browser sanity gate (``_ship.visual_qa_gate``), and the
PR-metadata validator. Those leaf gates plus their failure payloads live here
so ``pr.py`` stays within the module-health LOC bar; ``pr.py`` re-imports them
and keeps the ``_run_ship_gates`` orchestrator (so the existing
``patch.object(pr, "_run_visual_qa_gate")`` test seams keep resolving against
``pr``'s namespace).
"""

import logging
from functools import partial
from typing import TypedDict

from teatree import visual_qa
from teatree.core.backend_factory import code_host_for_repo_from_overlay
from teatree.core.backend_protocols import BackendResolutionError, CodeHostBackend
from teatree.core.gates.debt_delta_gate import evaluate_ship_diff_gates
from teatree.core.gates.e2e_mandatory_gate import GateScope
from teatree.core.gates.pr_budget_gate import PrBudgetExceededError, check_pr_budget
from teatree.core.management.commands._ship.exec import ShippingGateFailure
from teatree.core.management.commands._ship.fsm import reconcile_fsm_for_ship
from teatree.core.merge.ticket_gates import merge_e2e_verdict, repo_e2e_refusal
from teatree.core.modelkit.gate_verdict import read_or_refuse
from teatree.core.models import Session, Ticket, Worktree
from teatree.core.models.self_review import SelfReview
from teatree.core.models.shippable_work import shipping_checkout
from teatree.core.models.ticket_checkouts import CheckoutHeadReader
from teatree.core.worktree.branch_currency import require_current_branch
from teatree.core.worktree.branch_landed import pr_from_branch_would_be_empty
from teatree.core.worktree.target_branch import resolve_target_branch
from teatree.utils import git
from teatree.utils.git_default_branch import default_branch_or_empty
from teatree.utils.git_remote import host_from_remote
from teatree.utils.git_remote_ops import configured_remote_url
from teatree.utils.run import CommandFailedError

_log = logging.getLogger(__name__)


class BranchCurrencyFailure(TypedDict):
    """Pre-ship branch-currency gate refusal.

    Returned when ``origin/<target>`` has advanced past the branch
    point and merge-tree predicts conflicts. The branch must be
    manually merged and resolved before cold review.
    """

    allowed: bool
    error: str
    hint: str
    branch: str
    target: str


class NoCommitsAheadError(TypedDict):
    error: str
    branch: str
    base: str


def assert_commits_ahead_of_base(worktree: Worktree) -> NoCommitsAheadError | None:
    """Block a hollow ship: the branch must be ahead of base by a commit AND by content.

     The phase gate answers "is the work attested?"; this answers "is
     there actually anything to ship?". Without it, a
     reviewer-approved-but-uncommitted (or committed-elsewhere) branch
     produced a hollow ``state: shipped`` — the CLI reported success, the
     FSM advanced, then ``execute_ship`` later failed with "No commits
     between main and branch", deferring the real failure into the async
     worker where it is easy to miss.

     Counting commits answers it only by SHA, which a squash-merge rewrites: a
     branch that shipped and then merged the base back is ahead by several commits
     and delivers nothing, so the forge opens a zero-file PR instead of refusing.
    The content half asks git the three-dot question the forge itself
     diffs a pull request on.

     Blocks **only on a confirmed zero** — ``rev_count(base..branch) == 0``, or a delta git
     proved empty — naming the branch, the base it was compared against, and a remedy. A
     three-dot probe measures that the delta is empty, never WHY, so neither arm names a cause.
     If git introspection cannot be performed (no real repo, base undetectable, git error) the
     state is *unverifiable* — distinct from a confirmed zero — so the gate proceeds rather
     than blocking on an unknown, which is also what an unreadable three-dot probe reports.
    """
    repo = worktree.checkout_path
    branch = worktree.branch
    if not repo or not branch:
        return None
    if not (default := default_branch_or_empty(repo)):
        _log.warning(
            "assert_commits_ahead_of_base: could not verify commits ahead of base for branch %r in %r "
            "(the default branch cannot be read) — proceeding fail-open; execute_ship re-checks.",
            branch,
            repo,
        )
        return None
    base = f"origin/{default}"
    try:
        ahead = git.rev_count(repo=repo, range_spec=f"{base}..{branch}")
    except (CommandFailedError, RuntimeError, ValueError) as exc:
        # This fails OPEN on an unverifiable probe (proceed), and a git-introspection
        # failure looks like a clean pass on the CLI. Log a warning so a mistaken
        # PR_OPENED whose hollowness could not be confirmed leaves a breadcrumb — the
        # async ``execute_ship`` still re-checks and fails loudly if hollow.
        _log.warning(
            "assert_commits_ahead_of_base: could not verify commits ahead of base for branch %r in %r "
            "(%s) — proceeding fail-open; execute_ship re-checks.",
            branch,
            repo,
            exc,
        )
        return None  # unverifiable is not a confirmed zero — do not block
    if ahead > 0:
        if not pr_from_branch_would_be_empty(repo, branch, base):
            return None
        return NoCommitsAheadError(
            error=(
                f"Refusing to ship: branch {branch!r} carries no changes over {base} — "
                f"its pull request would carry zero files. If work is missing, commit it on "
                f"{branch!r} and retry `pr create`; if it already landed, tear the worktree "
                f"down instead of shipping."
            ),
            branch=branch,
            base=base,
        )
    return NoCommitsAheadError(
        error=(
            f"Refusing to ship: branch {branch!r} has 0 commits ahead of {base} — "
            f"nothing to push (work uncommitted or committed elsewhere). "
            f"Commit the work on {branch!r}, then retry `pr create`."
        ),
        branch=branch,
        base=base,
    )


def run_branch_currency_gate(
    ticket: Ticket,
    worktree: Worktree,
) -> BranchCurrencyFailure | None:
    """Predict target conflicts before the rest of the ship gates.

    A clean behind branch keeps its reviewed head. A wrong checkout refuses
    before the fetch; a predicted conflict refuses without mutating the tree.
    Fetch failures (offline, auth) are inconclusive — same posture as
    :mod:`teatree.core.gates.clone_guard`.
    """
    repo = worktree.checkout_path
    branch = worktree.branch
    if not repo or not branch:
        return None
    target = resolve_target_branch(ticket, repo)

    result = require_current_branch(repo, branch, target=target)
    if result["error"]:
        return BranchCurrencyFailure(
            allowed=False,
            error=result["error"],
            hint=result["hint"] or "",
            branch=branch,
            target=target,
        )
    return None


def check_shipping_gate(
    ticket: Ticket, *, head: str | None = None, repo: str = "", queue_review: bool = True
) -> ShippingGateFailure | None:
    """Reconcile ``ticket.state`` from the session, or block with missing phases.

    ``Session.visited_phases`` is the single source of truth. When the required phases
    are present this auto-walks the FSM to SELF_REVIEWED so ``ticket.ship()`` is legal —
    the gate and ``ticket.state`` cannot disagree. When phases are missing it returns
    structured JSON with the exact ``missing`` list so the calling agent can satisfy the
    gate rather than hitting a raw ``TransitionNotAllowed``.
    """
    from teatree.core.models.errors import QualityGateError

    # The canonical earliest session; the gate only READS — create=False so a gate check
    # never mints a session as a side effect.
    session = ticket.find_phase_session()
    if session is None:
        # No session => no attested work; nothing to reconcile. Returning
        # ``None`` here would let ``ticket.ship()`` raise a raw
        # ``TransitionNotAllowed`` from a non-SELF_REVIEWED state, breaking the
        # "pr create never raises a raw TransitionNotAllowed" invariant.
        required = Session._REQUIRED_PHASES.get("shipping", [])  # noqa: SLF001 — intentional access to a sibling's internal within the same subsystem
        return ShippingGateFailure(
            allowed=False,
            error="No session: no attested work to reconcile.",
            missing=list(required),
            hint="Run the work through the loop, or record it by hand with `lifecycle visit-phase`, then retry.",
        )
    try:
        # Single source of truth = the union of phase records across ALL
        # the ticket's sessions, not just the latest. FSM-advancing
        # `visit-phase` forks fresh sessions by design; the required phases
        # are legitimately scattered across the ticket lifecycle.
        session.check_gate_across_ticket("shipping")
    except QualityGateError as exc:
        # Only canonical phase visits satisfy the gate. A legacy raw spelling
        # cannot make the refusal report claim that no phase is missing.
        visited, _ = ticket.aggregate_phase_records()
        required = Session._REQUIRED_PHASES.get("shipping", [])  # noqa: SLF001 — intentional access to a sibling's internal within the same subsystem
        missing = [p for p in required if p not in visited]
        return ShippingGateFailure(
            allowed=False,
            error=f"Gate check failed: {exc}",
            missing=missing,
            hint=(
                "Queue each missing phase with `t3 <overlay> tasks create <ticket_id> --phase <phase>`: the result of "
                "the run that does it records it. Then retry."
            ),
        )

    if head is None:
        head, checkout_repo = CheckoutHeadReader.read(shipping_checkout(ticket))
        repo = repo or checkout_repo
    if held := _held_pre_pr_self_review(ticket, head):
        return held
    if owed := _self_review_owed_at_head(ticket, head, repo, queue_review=queue_review):
        return owed

    # Gate passed -> the work is attested. Reconcile the FSM so ``ship()``
    # is legal and drain any orphan reviewing task (gate-verified only).
    reconcile_fsm_for_ship(ticket, consume_reviewing_tasks=True)
    return None


def _held_pre_pr_self_review(ticket: Ticket, ship_head: str) -> ShippingGateFailure | None:
    """Refuse a pre-ship ticket whose self-review held at the head it ships; once shipped, the PR review governs."""
    if ticket.state not in Ticket.pre_ship_states():
        return None
    if (review := SelfReview.open_hold_for(ticket, head=ship_head)) is None:
        return None
    return ShippingGateFailure(
        allowed=False,
        error=(
            f"Code review HOLD at {review.reviewed_sha or 'an unrecorded head'} (reviewing task {review.task_pk}): "
            f"{len(review.findings)} finding(s) unaddressed."
        ),
        missing=[],
        hint=(
            f"Fix the findings — `t3 <overlay> ticket rework-hold {ticket.pk}` queues them as a coding task, "
            "and a fresh merge_safe code review clears the hold."
        ),
    )


def _self_review_owed_at_head(
    ticket: Ticket, head: str, repo: str = "", *, queue_review: bool = True
) -> ShippingGateFailure | None:
    """Refuse an MR whose exact head has no merge_safe self-review; runs before the reconcile drains reviewing tasks.

    *repo* names the checkout being opened, so a ticket with MRs in several repos is read per repo.
    A preview passes ``queue_review=False``: it reports the owed review and queues nothing.
    """
    if ticket.state not in Ticket.pre_ship_states():
        return None
    if not (owed := SelfReview.owed_before_open(ticket, head, repo=repo, queue_review=queue_review)):
        return None
    return ShippingGateFailure(
        allowed=False,
        error=owed,
        missing=[],
        hint="The MR opens once a merge_safe code review of this exact head is recorded; re-run the ship then.",
    )


def ship_head(worktree: Worktree) -> str:
    """The head ``pr create`` is about to push, or ``""`` when git cannot read it."""
    try:
        return git.head_sha(repo=worktree.checkout_path)
    except (CommandFailedError, OSError):
        return ""


class E2EMandatoryGateFailure(TypedDict):
    """Pre-ship mandatory-E2E gate refusal.

    Returned when the change is customer-display-impacting but has no green E2E
    evidence at the reviewed tree and no recorded user bypass. ``error`` names
    both remedies verbatim (the record-e2e-run command and the e2e-bypass
    command).
    """

    allowed: bool
    error: str


def run_e2e_mandatory_gate(ticket: Ticket, worktree: Worktree) -> E2EMandatoryGateFailure | None:
    """Whether a review request waits for E2E evidence after this ship opens the merge request.

    Asks :func:`~teatree.core.merge.ticket_gates.merge_e2e_verdict` for the checkout's own repository, over the
    diff the visual-QA gate reads and the head about to ship, so a repository outside mandatory e2e owes none.
    Returns a structured failure naming both remedies on a block, or ``None`` when nothing is owed. A HEAD git
    cannot read means the gate did not run, so it refuses; so does an unreadable diff no bypass covers.
    """
    repo_path = worktree.checkout_path
    refusal = repo_e2e_refusal(
        ticket,
        GateScope(
            repo_slug=_remote_slug(repo_path),
            judge=partial(merge_e2e_verdict, before_review=True),
            repo_host=host_from_remote(configured_remote_url(repo_path)),
        ),
        read_head=lambda: read_or_refuse(f"the HEAD of {repo_path}", lambda: git.head_sha(repo=repo_path)),
        read_diff=lambda: visual_qa.changed_files(repo=repo_path),
        read_deleted=lambda: git.changed_files(repo=repo_path, deleted_only=True),
    )
    return E2EMandatoryGateFailure(allowed=False, error=refusal) if refusal else None


def _remote_slug(repo_path: str) -> str:
    """The checkout's own repository on its forge; ``""`` (judged by the ticket's repositories) when unreadable."""
    try:
        return git.remote_slug(repo=repo_path)
    except CommandFailedError:
        return ""


class PrBudgetGateFailure(TypedDict):
    """Pre-ship per-(repo, ticket) open-PR budget refusal.

    Returned when this ticket already holds ``MAX_OPEN_PRS_PER_REPO_PER_TICKET``
    other open PRs in the ship repo. ``error`` names the offending count.
    """

    allowed: bool
    error: str


def run_pr_budget_gate(ticket: Ticket, worktree: Worktree) -> PrBudgetGateFailure | None:
    """Refuse a ship that would breach the ticket's open-PR budget in this repo.

    Resolves the ship repo's slug from the worktree's git remote and delegates to
    the core :func:`check_pr_budget` policy. Returns a typed
    failure (the ship-gate chain's return style) rather than letting the raise
    escape. A repo whose slug cannot be resolved is a no-op (nothing to budget against).
    """
    repo_path = (worktree.checkout_path) if worktree else "."
    if not (slug := _remote_slug(repo_path)):
        return None
    try:
        check_pr_budget(
            ticket,
            slug,
            host=_resolve_host_for_repo(repo_path, ticket.overlay or None),
            shipping_branch=worktree.branch,
        )
    except PrBudgetExceededError as exc:
        return PrBudgetGateFailure(allowed=False, error=str(exc))
    return None


def _resolve_host_for_repo(repo_path: str, overlay_name: str | None) -> CodeHostBackend | None:
    """The repo's code host for the Stage 3 forge backstop, or ``None`` (fail open).

    A missing/mismatched credential surfaces the budget check to the local-only
    path rather than blocking the ship — same fail-open posture the forge query
    itself takes on a transport error.
    """
    try:
        return code_host_for_repo_from_overlay(repo_path, overlay_name)
    except BackendResolutionError:
        return None


class DebtDeltaGateFailure(TypedDict):
    """Pre-ship net-new-tech-debt refusal.

    Returned when the ship diff introduces a
    net-new suppression (``# noqa`` / ``# type: ignore`` / ``# pragma: no cover``
    / unreferenced skip / new ``per-file-ignores`` / lowered coverage floor) that
    no plan-manifest ``approved_debt`` waiver covers. ``error`` names each offending line.
    """

    allowed: bool
    error: str


def run_debt_delta_gate(ticket: Ticket, worktree: Worktree) -> DebtDeltaGateFailure | None:
    """Refuse a ship whose diff introduces unwaived net-new tech debt.

    Resolves the ship worktree's repo path and delegates to the shared
    :func:`evaluate_ship_diff_gates` orchestration (the same one the ``ensure-pr`` orphan
    path uses), wrapping its refusal message into the ship-gate chain's return style.
    A worktree whose diff cannot be read refuses as DID NOT RUN.
    """
    repo_path = (worktree.checkout_path) if worktree else "."
    error = evaluate_ship_diff_gates(ticket, repo_path)
    if error is not None:
        return DebtDeltaGateFailure(allowed=False, error=error)
    return None


class FleetClaimFenceFailure(TypedDict):
    """Pre-ship fleet-claim fence refusal (fleet-safety Stage 2).

    Returned when the ship's ticket carries a fleet claim (an issue-implementer
    marker with a fencing sha) this instance can no longer confirm it holds;
    ``error`` names the failing ownership check.
    """

    allowed: bool
    error: str


def run_fleet_claim_fence_gate(ticket: Ticket, worktree: Worktree) -> FleetClaimFenceFailure | None:
    """Refuse to open the PR for a claimed work item this instance no longer holds.

    The fence (:func:`teatree.core.fleet.wire.ticket_claim_loss`): when the ticket was
    claimed through the Stage 2 mutex, re-read ``refs/teatree/claims/<slug>`` and
    confirm it is still this tenure's: the sha the marker recorded, or a claim record
    carrying this instance's id and the marker's claim lineage. A ticket with no fleet
    claim is a no-op.
    """
    from teatree.core.fleet import wire

    repo_path = worktree.checkout_path if worktree else ""
    loss = wire.ticket_claim_loss(ticket, repo_path)
    if loss is None:
        return None
    return FleetClaimFenceFailure(allowed=False, error=f"Refusing to ship at the fleet claim check: {loss}.")
