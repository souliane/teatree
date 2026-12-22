"""Pull request helpers: validate gates and start an async or inline ship.

Push and PR creation live in ``ShipExecutor`` (BLUEPRINT §4). The default path
enqueues ``execute_ship`` after ``ticket.ship()``; ``--sync`` runs the executor
before the FSM advances and returns the PR URL inline.
"""

import os
import re
from pathlib import Path
from typing import IO, Any, ClassVar, cast

from django_typer.management import command

from teatree.core.backend_factory import code_host_from_overlay
from teatree.core.evidence.test_plan_blocked_gate import BlockedTestPlanPostError
from teatree.core.gates.dod_gate import E2E_EVIDENCE_PENDING_KEY
from teatree.core.gates.orphan_guard import classify_branch
from teatree.core.machine_output import MachineOutputCommand, emit
from teatree.core.management.commands._close_keyword_gate import run_close_keyword_gate
from teatree.core.management.commands._closes_issue_crosscheck import run_closes_issue_crosscheck
from teatree.core.management.commands._ensure_pr import refresh_scope_error, settle_classified_pr
from teatree.core.management.commands._ensure_pr_remote import PUSHED_BRANCH_ROUTE, RemotePrText, ensure_remote_pr
from teatree.core.management.commands._ensure_pr_result import EnsurePrResult
from teatree.core.management.commands._pending_pr_commands import PendingPrCommands
from teatree.core.management.commands._pr_architectural_review import (
    publish_architectural_review,
    settle_review_obligation,
)
from teatree.core.management.commands._pr_control_db import ControlDbUnreachableError, unreachable_control_db_reason
from teatree.core.management.commands._pr_preview import (
    PrValidationError,
    ShipDryRun,
    ship_dry_run,
    validate_pr_metadata,
)
from teatree.core.management.commands._pr_ticket_resolve import TicketNotFoundError, resolve_ticket_or_refusal
from teatree.core.management.commands._pr_worktree import (
    WorktreeMissingError,
    _resolve_or_adopt_worktree,
    resolve_ship_target,
)
from teatree.core.management.commands._shared_code_host import no_code_host_error
from teatree.core.management.commands._ship.exec import (
    ShipEnqueued,
    ShipExecuted,
    ShippingGateFailure,
    _enqueue_ship,
    _ship_sync,
)
from teatree.core.management.commands._ship.fsm import reconcile_fsm_for_ship
from teatree.core.management.commands._ship.gates import (
    BranchCurrencyFailure,
    DebtDeltaGateFailure,
    E2EMandatoryGateFailure,
    FleetClaimFenceFailure,
    NoCommitsAheadError,
    PrBudgetGateFailure,
)
from teatree.core.management.commands._ship.gates import assert_commits_ahead_of_base as _assert_commits_ahead_of_base
from teatree.core.management.commands._ship.gates import check_shipping_gate as _check_shipping_gate
from teatree.core.management.commands._ship.gates import run_branch_currency_gate as _run_branch_currency_gate
from teatree.core.management.commands._ship.gates import run_debt_delta_gate as _run_debt_delta_gate
from teatree.core.management.commands._ship.gates import run_e2e_mandatory_gate as _run_e2e_mandatory_gate
from teatree.core.management.commands._ship.gates import run_fleet_claim_fence_gate as _run_fleet_claim_fence_gate
from teatree.core.management.commands._ship.gates import run_pr_budget_gate as _run_pr_budget_gate
from teatree.core.management.commands._ship.gates import ship_head as _ship_head
from teatree.core.management.commands._ship.visual_qa_gate import VisualQAGateFailure
from teatree.core.management.commands._ship.visual_qa_gate import run_visual_qa_gate as _run_visual_qa_gate
from teatree.core.management.commands._test_plan.evidence_post import post_evidence
from teatree.core.management.commands._test_plan.evidence_request import EvidencePost
from teatree.core.management.commands._test_plan.mr_post import TestPlanMediaError as _TestPlanMediaError
from teatree.core.management.commands._void_merge_commands import VoidMergeCommands
from teatree.core.management.db_free_checks import without_database_checks
from teatree.core.management.refusal_exit import RefusalExitTyperCommand
from teatree.core.modelkit.phases import normalize_phase
from teatree.core.models import Ticket, Worktree
from teatree.core.on_behalf_gate_recorded import OnBehalfPostBlockedError
from teatree.core.overlay_loader import get_overlay
from teatree.core.provision.followup_adopt import reopen_ticket_for_followup
from teatree.core.send_proxy import OutboundBlockedError
from teatree.types import RawAPIDict
from teatree.utils import git
from teatree.utils.default_branches import NON_FEATURE_BRANCHES
from teatree.utils.run import CommandFailedError
from teatree.utils.stdin_text import text_or_stdin

# The host create/update-comment response shape returned by the comment commands.
type CommentResult = dict[str, object]

_IMAGE_URL_RE = re.compile(r"!\[([^\]]*)\]\((/uploads/[^\)]+)\)")
_EXTERNAL_LINK_RE = re.compile(r"https?://(?:www\.)?(?:notion\.so|linear\.app|jira\.\S+)/\S+")


def _run_precheck_ship_gates(
    ticket: Ticket,
    worktree: Worktree,
    *,
    dry_run: bool = False,
) -> ShippingGateFailure | BranchCurrencyFailure | PrBudgetGateFailure | DebtDeltaGateFailure | None:
    """The cheap state/text prechecks — first failure or ``None``.

    Grouped so ``_run_ship_gates`` stays within the return-count gate and the
    cheap gates run as one fail-fast block before the expensive diff-rendering
    gates. Order: branch-currency (first so a predicted target conflict
    refuses before the rest), the phase/shipping gate, the PR-budget gate,
    then the debt-delta gate — the last two both cheap, so a
    ticket over its open-PR budget or introducing net-new tech debt fails before
    any push creates an orphan remote branch.
    """
    currency_error = _run_branch_currency_gate(ticket, worktree)
    if currency_error is not None:
        return currency_error
    gate_error = _check_shipping_gate(
        ticket, head=_ship_head(worktree), repo=worktree.repo_path, queue_review=not dry_run
    )
    if gate_error is not None:
        return gate_error
    budget_error = _run_pr_budget_gate(ticket, worktree)
    if budget_error is not None:
        return budget_error
    return _run_debt_delta_gate(ticket, worktree)


def _run_ship_gates(
    ticket: Ticket,
    worktree: Worktree,
    *,
    skip_visual_qa: str = "",
    title: str = "",
    dry_run: bool = False,
) -> (
    ShippingGateFailure
    | VisualQAGateFailure
    | BranchCurrencyFailure
    | E2EMandatoryGateFailure
    | FleetClaimFenceFailure
    | PrBudgetGateFailure
    | DebtDeltaGateFailure
    | PrValidationError
    | None
):
    """Run the pre-ship gates in order; return the first failure or ``None``.

    Composed out of ``create`` so the command stays within the
    return-count gate and the gate sequence is independently testable.
    The cheap state/text prechecks (:func:`_run_precheck_ship_gates` —
    branch-currency, shipping, PR-budget, debt-delta) run FIRST as one
    fail-fast block, then the fleet-claim fence (fleet-safety Stage 2,
    inert unless the kill-switch is on), then the overlay close-keyword
    gates, then the expensive diff-rendering gates (visual-QA, mandatory-E2E)
    so all of them see the post-branch-currency tree.

    ``title`` is the explicit ``--title`` override: it reaches the ship only
    after the gates pass, so it is threaded into ``validate_pr_metadata``
    here — otherwise the preflight would validate the regenerated commit
    subject rather than the title that will actually ship.
    """
    precheck_error = _run_precheck_ship_gates(ticket, worktree, dry_run=dry_run)
    if precheck_error is not None:
        return precheck_error
    # Fleet-safety Stage 2: refuse to open a PR for a claimed work item this
    # instance no longer holds (stolen claim, or ref infra unreachable). Inert
    # when the ticket carries no fleet claim.
    fence_error = _run_fleet_claim_fence_gate(ticket, worktree)
    if fence_error is not None:
        return fence_error
    # Overlay-scoped: no-op unless the overlay forbids auto-close
    # trailers; raises SystemExit with the offending line otherwise.
    run_close_keyword_gate(ticket, worktree)
    # Overlay-scoped: for overlays that auto-close via ``Closes #N``,
    # cross-check each referenced issue is real + open on the target repo —
    # a teatree task id is not an issue number. Raises SystemExit on a
    # closed/missing target; warns (non-blocking) on an unrelated title.
    run_closes_issue_crosscheck(ticket, worktree)
    visual_qa_error = _run_visual_qa_gate(ticket, worktree, skip_reason=skip_visual_qa)
    if visual_qa_error is not None:
        return visual_qa_error
    # Without green posted E2E evidence at the reviewed tree the MR still opens; its review request and the
    # merge CLEAR wait for the evidence.
    if _run_e2e_mandatory_gate(ticket, worktree) is not None:
        ticket.merge_extra(set_keys={E2E_EVIDENCE_PENDING_KEY: True})
    return validate_pr_metadata(ticket, worktree, title=title)


def _run_skip_validation_path(
    ticket: Ticket,
    ship_worktree: Worktree,
    *,
    skip_mr_format_check: bool,
    title: str,
) -> PrValidationError | None:
    """Reconcile the FSM for a ``--skip-validation`` ship, then run the cheap format check.

    ``--skip-validation`` is the user-authorized attestation substitute (the
    gate-fixer bootstrap, /t3:ship §5 #2): the FSM must follow the authorization
    or ``ship()`` is structurally impossible from a non-SELF_REVIEWED state. It
    skips the HEAVY gates (visual QA, branch currency, FSM phase check) but NOT
    the cheap, deterministic MR title/description format check — a non-compliant
    title must not slip onto GitLab via the bypass; only the explicit
    ``--skip-mr-format-check`` opt-in disables the format check too.
    """
    ticket.merge_extra(pop_keys=["visual_qa"])
    reconcile_fsm_for_ship(ticket)
    if skip_mr_format_check:
        return None
    return validate_pr_metadata(ticket, ship_worktree, title=title)


def _dispatch_ship(
    ticket: Ticket,
    worktree: Worktree,
    *,
    title: str,
    dry_run: bool,
    sync: bool,
) -> ShipDryRun | ShipExecuted | ShipEnqueued | ShippingGateFailure:
    """Pick the ship execution mode once the gates have all passed.

    ``dry_run`` previews without transitioning; ``sync`` runs the ship
    inline; the default enqueues it for a worker.
    """
    if dry_run:
        return ship_dry_run(ticket, worktree, title=title)
    if sync:
        return _ship_sync(ticket, title)
    return _enqueue_ship(ticket, title)


def _validate_repo_and_resolve_branch(repo: str, repo_path: str, branch: str) -> tuple[str, EnsurePrResult | None]:
    """Validate ``--repo`` is a real git checkout and resolve the branch to classify.

    ``--repo`` must be a filesystem path, never a forge slug (``owner/repo``) — ``git -C <slug>`` fails, and
    that failure must not read as SYNCED. The omitted-``--repo`` default is checked too: under the containerized
    ``t3`` the process cwd is the image WORKDIR, and "not on a feature branch" there is a verdict about a branch
    nobody read. A detached HEAD's push names its branch only in the ``PRE_COMMIT_REMOTE_BRANCH`` prek sets for
    the pre-push hook. Returns ``(branch_name, None)`` on success, or ``("", <result>)`` — the early
    :class:`EnsurePrResult` the caller returns as-is — when validation stops the command before classification.
    """
    if not git.check(repo=repo_path, args=["rev-parse", "--is-inside-work-tree"]):
        named = f"--repo {repo!r}" if repo else f"the process cwd {str(Path.cwd())!r} (no --repo given)"
        return "", EnsurePrResult(
            error=(
                f"{named} is not a git checkout on this filesystem. Pass --repo with a "
                "path to a local clone or worktree (e.g. '/path/to/repo'), "
                "not a forge slug like 'owner/repo'."
            ),
            hint=PUSHED_BRANCH_ROUTE,
        )
    branch_name = branch or git.current_branch(repo=repo_path)
    pushed_ref = os.environ.get("PRE_COMMIT_REMOTE_BRANCH", "")
    if branch_name in {"", "HEAD"} and pushed_ref.startswith("refs/heads/"):
        branch_name = pushed_ref.removeprefix("refs/heads/")
    if not branch_name or branch_name in NON_FEATURE_BRANCHES:
        return "", EnsurePrResult(skipped="not on a feature branch", branch=branch_name)
    return branch_name, None


class Command(VoidMergeCommands, PendingPrCommands, MachineOutputCommand, RefusalExitTyperCommand):
    """Pull-request delivery: ship-gated creation, the pending-PR sweep, and test-plan posting."""

    # Every refusal below is RETURNED, not raised, so an in-process caller
    # can route on it — the base class is what stops the shell reading that as a
    # success and running the next command in a `ship && clear` chain. `ensure-pr`
    # is the one exemption: it runs inside the pre-push hook, where reporting a
    # refusal and letting the push through is the designed behaviour.
    soft_refusal_commands: ClassVar[frozenset[str]] = frozenset({"ensure-pr"})

    def get_check_kwargs(self, options: dict[str, Any]) -> dict[str, Any]:
        return without_database_checks(super().get_check_kwargs(options))

    @command()
    # PLR0913: this signature IS the CLI contract — django-typer derives
    # --title/--dry-run/--skip-validation/--skip-visual-qa/--sync by
    # introspecting these kwargs; bundling them into a dataclass would delete
    # the flags. Same targeted-noqa-for-framework-reality pattern as SLF001
    # (framework internals).
    # ast-grep-ignore: ac-django-no-complexity-suppressions
    def create(  # noqa: PLR0913 — wide signature by design: each parameter is a distinct required input
        self,
        ticket_id: str,
        *,
        title: str = "",
        dry_run: bool = False,
        skip_validation: bool = False,
        skip_mr_format_check: bool = False,
        skip_visual_qa: str = "",
        sync: bool = False,
        adopt_worktree: bool = False,
    ) -> (
        ShipEnqueued
        | ShipExecuted
        | ShipDryRun
        | PrValidationError
        | VisualQAGateFailure
        | BranchCurrencyFailure
        | E2EMandatoryGateFailure
        | FleetClaimFenceFailure
        | PrBudgetGateFailure
        | ShippingGateFailure
        | WorktreeMissingError
        | NoCommitsAheadError
        | TicketNotFoundError
        | ControlDbUnreachableError
    ):
        """Validate ship gates and trigger the ship transition.

        Default (async): the ship is *queued* — ``execute_ship`` pushes the
        branch and opens the PR only when a worker drains the django-tasks
        queue. The result carries an explicit ``warning`` so a no-worker
        context does not look like a completed ship.

        ``--sync``: push and open the PR inline before advancing the FSM, so
        both finish before the command returns — no worker required. Use
        this for interactive / ``uv run`` invocations where nothing is
        draining the queue.

        ``ticket_id`` accepts the internal DB pk, the full issue URL, or the
        bare issue number (resolved against ``Ticket.issue_url``).

        ``--title`` overrides the PR title (default: last commit subject).
        ``--sync`` hands it to the ship; the queued ship reads ``ticket.extra['pr_title_override']``.

        ``--skip-validation`` skips the heavy ship gates (visual QA, branch
        currency, FSM phase check) but STILL runs the cheap MR
        title/description format check. ``--skip-mr-format-check`` is the
        separate, explicit opt-in that disables that format check too — needed
        only in the rare case where a non-canonical title must ship anyway.

        ``--adopt-worktree`` opens a follow-up PR on a ticket whose prior PR
        already merged and whose worktree row was torn down: it attaches
        the invoking on-disk worktree as a new row and reopens the terminal
        ticket to a shippable state once the hollow-ship guard confirms the
        fresh branch has real commits — so already-merged work is never re-shipped.

        A ``Ticket`` row is REQUIRED by design, not by accident: this command IS the
        FSM ship transition and every gate it runs is keyed on the row. A ticketless
        checkout that only needs a PR opened uses ``pr ensure-pr``.
        """
        # An unreachable control DB and a missing Ticket row are the two
        # ways this command can have no ticket to ship, and each carries its own
        # remedy — never a bare OperationalError or DoesNotExist, which invites a
        # manual `gh pr create`.
        resolved_ticket = resolve_ticket_or_refusal(ticket_id)
        if not isinstance(resolved_ticket, Ticket):
            return resolved_ticket
        ticket = resolved_ticket
        # The follow-up-PR case — a terminal ticket whose prior PR's
        # worktree row was torn down. With --adopt-worktree, attach the invoking
        # on-disk worktree as a new row (guarded) and continue through the
        # managed path; without it (or on a never-provisioned ticket), refuse.
        resolved = _resolve_or_adopt_worktree(ticket, adopt_worktree=adopt_worktree)
        if isinstance(resolved, Worktree):
            resolved = resolve_ship_target(ticket, resolved, adopted=adopt_worktree)
        if not isinstance(resolved, Worktree):
            return resolved
        ship_worktree = resolved

        # Refuse a hollow ship — the branch ShipExecutor will
        # actually push (the canonical resolver, so the check
        # matches what is shipped) must have ≥1 commit ahead of base.
        # Placed before BOTH the gate and the --skip-validation
        # reconcile so no path can advance the FSM to a hollow PR_OPENED.
        no_commits = _assert_commits_ahead_of_base(ship_worktree)
        if no_commits is not None:
            return no_commits

        # Only after the hollow-ship guard passes (the fresh branch
        # has real commits ahead of base) does an adopted terminal ticket get
        # reopened to a shippable FSM state — so a mistakenly-merged branch is
        # refused above, before any FSM advance, never re-shipped. A no-op unless
        # the ticket sits in MERGED/DELIVERED.
        if adopt_worktree:
            reopen_ticket_for_followup(ticket)

        if not skip_validation:
            gate_failure = _run_ship_gates(
                ticket, ship_worktree, skip_visual_qa=skip_visual_qa, title=title, dry_run=dry_run
            )
            if gate_failure is not None:
                return gate_failure
        else:
            format_error = _run_skip_validation_path(
                ticket, ship_worktree, skip_mr_format_check=skip_mr_format_check, title=title
            )
            if format_error is not None:
                return format_error

        return _dispatch_ship(ticket, ship_worktree, title=title, dry_run=dry_run, sync=sync)

    @command(name="ensure-pr")
    def ensure_pr(
        self,
        branch: str = "",
        repo: str = "",
    ) -> EnsurePrResult:
        """Create a PR for an orphan branch (idempotent, no-op when a PR already exists).

        An orphan is a branch with commits not on the repo's default branch
        (resolved per-repo via ``refs/remotes/origin/HEAD``) after subject-
        match + tree-equality checks and no open PR. When this runs inside a
        git pre-push hook for a *first* push, the branch is not yet on the
        remote — creating the PR is deferred so the push proceeds.

        ``--repo`` must be a filesystem path to a git checkout, never a forge
        slug (``owner/repo``) — validated up front so that mistake surfaces
        as a clear error instead of a silently misclassified branch.

        The control-DB topology is read BEFORE the classification, because it is a
        statement about where this code is running rather than an exception to
        recover from afterwards. Every path past the classification needs the ORM —
        ``create_or_defer_pr`` resolves the owning ``Worktree``, the PR budget, and
        the forge credentials through it — so a process that cannot open the
        control DB dies on a raw ``OperationalError`` the classifier cannot
        report. Skipping with the reason keeps the pre-push hook it runs inside
        from being wedged by a reachability fact.
        """
        repo_path = repo or "."
        branch_name, early_result = _validate_repo_and_resolve_branch(repo, repo_path, branch)
        if early_result is not None:
            return early_result

        if scope_error := refresh_scope_error(repo_path, branch_name):
            return scope_error
        unreachable = unreachable_control_db_reason()
        if unreachable is not None:
            return EnsurePrResult(skipped=unreachable, branch=branch_name)

        if review := settle_review_obligation(repo_path, branch_name):
            return review
        try:
            report = classify_branch(repo_path, branch_name)
        except CommandFailedError as exc:
            return EnsurePrResult(
                branch=branch_name,
                error=f"could not determine sync status of {branch_name!r} in {repo_path!r}: {exc}",
            )

        return settle_classified_pr(report, repo_path, branch_name)

    @command(name="publish-review")
    def publish_review(self, *, branch_name: bool = False) -> str | EnsurePrResult:
        """Publish the current architectural review, or print its assigned branch with --branch-name."""
        result = publish_architectural_review(branch_name=branch_name)
        if isinstance(result, dict):
            self.print_result = False
            emit(result, json_output=True, out=cast("IO[str]", self.stdout), err=cast("IO[str]", self.stderr))
        return result

    @command(name="ensure-remote-pr")
    def ensure_remote_pr(
        self,
        project: str = "",
        branch: str = "",
        title: str = "",
        description_file: str = "",
        *,
        draft: bool = False,
    ) -> EnsurePrResult:
        """Open the PR for a branch that exists on the forge only (idempotent: an open PR is returned).

        ``--project`` is a forge URL or a GitLab project path. No local checkout is read, so
        ``--title`` is required and ``--description-file -`` reads the description from stdin;
        no other value is accepted, so no file on this machine is ever read.
        """
        result = ensure_remote_pr(project, branch, RemotePrText(title, description_file, draft=draft))
        self.print_result = False
        emit(result, json_output=True, out=cast("IO[str]", self.stdout), err=cast("IO[str]", self.stderr))
        return result

    @command(name="check-gates")
    def check_gates(self, ticket_id: int, target_phase: str = "shipping") -> dict[str, object]:
        """Check whether session gates allow a phase transition (cross-session)."""
        from teatree.core.models.errors import QualityGateError

        canonical_target = normalize_phase(target_phase)
        ticket = Ticket.objects.get(pk=ticket_id)
        session = ticket.find_phase_session()
        if session is None:
            return {"allowed": False, "reason": "No active session", "missing": []}
        try:
            session.check_gate_across_ticket(canonical_target)
        except QualityGateError:
            visited, _ = ticket.aggregate_phase_records()
            canonical_visited = {normalize_phase(phase) for phase in visited}
            required = session._REQUIRED_PHASES.get(canonical_target, [])  # noqa: SLF001 — intentional access to a sibling's internal within the same subsystem
            missing = [p for p in required if p not in canonical_visited]
            return {"allowed": False, "missing": missing, "reason": f"{target_phase} requires: {', '.join(missing)}"}
        except (ValueError, KeyError) as exc:
            return {"allowed": False, "reason": str(exc), "missing": []}
        else:
            return {"allowed": True, "target_phase": canonical_target}

    @command(name="merge")
    def merge(self, pr: int, slug: str, *, repo_path: str = "", auto: bool = False) -> None:
        """Not available: refuses with a redirect to the §17.4 keystone.

        The keystone validates the ``MergeClear``, binds ``expected_head_oid`` and consumes the CLEAR with its
        ``MergeAudit``, attestation and ``mark_merged()`` in one transaction. It refuses
        symmetrically with the raw-merge prohibition guard so no out-of-band path
        survives (BLUEPRINT §17.1 invariant 8 / §17.4). Use ``ticket clear`` then
        ``ticket merge`` instead.
        """
        _ = (repo_path, auto)
        self.stderr.write(
            f"`t3 <overlay> pr merge` is removed: FSM-incoherent (no MergeClear "
            f"validation / SHA-binding / audit / mark_merged). Use the sanctioned keystone: "
            f"`t3 <overlay> ticket clear {pr} {slug} --reviewed-sha <sha> --reviewer-identity "
            f"<independent-reviewer> --blast-class <substrate|logic|docs>` then `t3 <overlay> "
            f"ticket merge <clear_id>` (substrate adds `--human-authorized <id>`). §17.1 inv 8 / §17.4."
        )
        raise SystemExit(1)

    @command(name="fetch-issue")
    def fetch_issue(self, issue_url: str) -> dict[str, object]:
        """Fetch issue details with embedded image URLs and external links."""
        host = code_host_from_overlay()
        if host is None:
            return {**no_code_host_error()}
        issue = host.get_issue(issue_url)
        description = str(issue.get("description", ""))

        # Extract embedded image paths (GitLab /uploads/ references)
        images = _IMAGE_URL_RE.findall(description)
        if images:
            issue["_embedded_images"] = [{"alt": alt, "path": path} for alt, path in images]

        # Extract external links (Notion, Linear, Jira)
        external_links = list(set(_EXTERNAL_LINK_RE.findall(description)))
        if external_links:
            issue["_external_links"] = external_links

        # Extract comments if available
        comments = issue.get("comments") or issue.get("notes")
        if isinstance(comments, list):
            for item in comments:
                if not isinstance(item, dict):
                    continue
                comment = cast("dict[str, object]", item)
                body = str(comment.get("body", ""))
                comment_images = _IMAGE_URL_RE.findall(body)
                if comment_images:
                    comment["_embedded_images"] = [{"alt": alt, "path": path} for alt, path in comment_images]

        return issue

    @command(name="detect-tenant")
    def detect_tenant(self) -> str:
        """Detect the current tenant variant from the overlay."""
        return get_overlay().detect_variant()

    @command(name="sweep")
    def sweep(self) -> RawAPIDict:
        """List all open PRs/MRs authored by the current user across the forge.

        Output is consumed by the ``/t3:sweeping-prs`` agent skill, which walks
        each PR sequentially: merges the default branch, fixes conflicts,
        monitors CI, and pushes — never rebases. The CLI itself only
        discovers; mutating actions live in the skill so the agent can
        prompt for non-default-base PRs and conflict resolution.
        """
        host = code_host_from_overlay()
        if host is None:
            return {**no_code_host_error()}

        author = get_overlay().config.get_gitlab_username() or host.current_user()
        if not author:
            return {
                "error": "Could not resolve author username — "
                "set it with `t3 <overlay> config_setting set <host>_username <value>`",
            }

        prs = host.list_my_prs(author=author)
        return {"author": author, "count": len(prs), "prs": prs}

    @command(name="post-test-plan")
    def post_test_plan(
        self,
        mr_iid: int,
        repo: str = "",
        title: str = "Test Plan",
        body: str = "",
        files: list[str] | None = None,
    ) -> dict[str, object]:
        """Post a test plan as a PR comment, and as a note on the ticket's issue when that issue is ours.

        Files are uploaded and verified before they are embedded, the body passes the blocked-body and leak
        gates, and an existing note is updated in place by its hidden marker. The MR note needs a recorded
        OnBehalfApproval for (<repo>!<mr>, "post_evidence") unless the posting credential is a declared bot of
        ours that authored the MR. posted_url is the link of the posted note.
        """
        body = text_or_stdin(body)
        host = code_host_from_overlay()
        if host is None:
            return {**no_code_host_error()}

        try:
            return post_evidence(
                host,
                EvidencePost(mr_iid=mr_iid, repo=repo, title=title, body=body, files=list(files or [])),
                write_out=self.stdout.write,
            )
        except (OnBehalfPostBlockedError, OutboundBlockedError, BlockedTestPlanPostError, _TestPlanMediaError) as err:
            return {"error": str(err)}
