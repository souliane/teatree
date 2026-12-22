import logging
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple, cast

from django.core.exceptions import ImproperlyConfigured

from teatree.core.authoring_credential import authorized_pr_host
from teatree.core.backend_factory import code_host_for_repo_from_overlay
from teatree.core.backend_protocols import BackendResolutionError, PullRequestSpec
from teatree.core.forge_push import push_branch
from teatree.core.forge_push_refs import BranchRef, local_tip
from teatree.core.gates.architecture_precheck_gate import warn_if_precheck_incomplete
from teatree.core.gates.debt_delta_gate import evaluate_ship_diff_gates
from teatree.core.gates.open_questions_gate import warn_if_open_questions_missing, warn_if_owner_ratification_unbacked
from teatree.core.gates.pr_budget_gate import PrBudgetExceededError, check_pr_budget
from teatree.core.gates.pr_creation_refusal import pr_publication_refusal
from teatree.core.merge.pr_assignee import overlay_pr_labels, pr_reviewers_for_remote, resolve_pr_assignee
from teatree.core.merge.pr_create_verify import verify_pr_exists
from teatree.core.merge.pr_url_record import forge_pr_url, record_pr_url, record_unverified_pr_url
from teatree.core.models.ticket_status import pr_open_hold
from teatree.core.overlay_loader import get_all_overlays
from teatree.core.push.pr_withheld import HELD_MERGE_REQUEST
from teatree.core.review.mr_text import TextRequest, ship_text
from teatree.core.review.mr_text_record import SentText
from teatree.core.runners.base import RunnerBase, RunnerResult
from teatree.core.runners.ship_branch import ShipBranchRefusedError, resolve_and_reconcile_branch
from teatree.core.runners.ship_pr_adoption import SHIP_HINT_KEYS, adopt_recorded_pr_url
from teatree.core.worktree.branch_currency import sha_conflicts_with_target
from teatree.core.worktree.branch_verdict import branch_is_landed
from teatree.core.worktree.docs_refresh_publication import publication_refusal
from teatree.core.worktree.target_branch import resolve_pr_target_branch, resolve_target_branch
from teatree.core.worktree.worktree_paths import paths_match
from teatree.quality.docs_scope import DOCS_REFRESH_BRANCH_PREFIX
from teatree.utils import git
from teatree.utils.default_branches import NON_FEATURE_BRANCHES

if TYPE_CHECKING:
    from teatree.core.backend_protocols import CodeHostBackend
    from teatree.core.models.ticket import Ticket
    from teatree.core.models.types import TicketExtra
    from teatree.core.models.worktree import Worktree

logger = logging.getLogger(__name__)


class PrSpecContext(NamedTuple):
    repo_path: str
    branch: str
    extra: "TicketExtra"


class ShipWorktreeAmbiguousError(RuntimeError):
    """Raised when a multi-repo ticket cannot say WHICH worktree the operator meant."""


def _unmatched_reason(invoking_path: str, invoking_branch: str) -> str:
    """Why no row could be identified — the actionable half of the refusal."""
    if invoking_path:
        return f"no recorded worktree is at the invoking path {invoking_path!r}"
    if invoking_branch:
        return f"no single repo holds the invoking branch {invoking_branch!r}"
    return "no invoking worktree could be identified"


def _ambiguity_message(ticket: "Ticket", rows: "list[Worktree]", repos: list[str], unmatched: str) -> str:
    """Name the ambiguity and how to resolve it — never a silently-picked row."""
    listing = "\n".join(f"  - {row.repo_path} on {row.branch!r} at {row.checkout_path}" for row in rows)
    return (
        f"Refusing to ship ticket {ticket.ticket_number}: it spans {len(repos)} repos "
        f"({', '.join(repos)}) — {unmatched}, so picking one would ship a repo you did "
        f"not name.\n"
        f"candidates:\n{listing}\n"
        "Run `pr create` from the worktree you mean. Under the containerized `t3` the "
        "host cwd crosses as FACTORY_INVOCATION_CWD, which the host launcher sets only for a cwd "
        "under a mounted worktree root — export it to the container-side path when your "
        "checkout lives elsewhere."
    )


def _row_at_invoking_path(rows: "list[Worktree]", invoking_path: str, invoking_branch: str) -> "Worktree | None":
    """The row whose on-disk worktree IS the invoking cwd, symlink-tolerant."""
    if not invoking_path:
        return None
    for row in rows:
        if not row.claims_a_path or not paths_match(row.checkout_path, invoking_path):
            continue
        if row.worktree_path or (Path(row.checkout_path) / ".git").is_file():
            return row
        if (
            invoking_branch
            and invoking_branch not in NON_FEATURE_BRANCHES
            and git.current_branch(repo=row.checkout_path) == invoking_branch
        ):
            return row
    return None


def _row_on_invoking_branch(rows: "list[Worktree]", invoking_branch: str) -> "Worktree | None":
    """The row on the invoking branch — only while ONE repo carries that name.

    ``workspace ticket`` mints ``Worktree.branch`` as ``<N>-ticket`` for every
    repo of a ticket, so the name is routinely shared across repos and cannot
    identify one; matching it there would pick the earliest row, which is the
    silent wrong-repo ship the refusal exists to prevent.
    """
    if not invoking_branch:
        return None
    matched = [row for row in rows if row.branch == invoking_branch]
    if len({row.repo_path for row in matched}) != 1:
        return None
    return matched[0]


def resolve_ship_worktree(ticket: "Ticket", extra: "TicketExtra") -> "Worktree | None":
    """The worktree to act on — the INVOKING one, not the earliest.

    ``worktrees.first()`` returns the earliest (often already-merged) row,
    so a reused ticket spanning N workstreams acted on a stale branch. ``pr
    create`` records where the operator stood — ``extra['ship_invoking_path']``,
    the checkout root, and ``extra['ship_invoking_branch']``, its git branch.

    The PATH is the identity and is tried first: it survives the ``<N>-ticket`` →
    ``<N>-<type>-<desc>`` rename :func:`resolve_and_reconcile_branch` performs
    mid-ship, and it tells apart the two repos the canonical
    ``<workspace>/<branch>/<repo-leaf>`` layout puts on the SAME branch name. The
    branch is the fallback, and only while one repo carries it.

    Falls back to the earliest row only when nothing identifies the invoking one
    and every row is the SAME repo. A ticket spanning several repos raises
    :class:`ShipWorktreeAmbiguousError` instead — ``first()`` there is routinely a
    different repo than the operator is standing in, and shipping it reports "0
    commits ahead" against a branch they never named.
    """
    rows = list(ticket.worktrees.order_by("pk"))
    invoking_path = str(extra.get("ship_invoking_path") or "")
    invoking_branch = str(extra.get("ship_invoking_branch") or "")
    matched = _row_at_invoking_path(rows, invoking_path, invoking_branch) or _row_on_invoking_branch(
        rows, invoking_branch
    )
    if matched is not None:
        return matched
    repos = sorted({row.repo_path for row in rows})
    if len(repos) > 1:
        raise ShipWorktreeAmbiguousError(
            _ambiguity_message(ticket, rows, repos, _unmatched_reason(invoking_path, invoking_branch))
        )
    return rows[0] if rows else None


class ShipExecutor(RunnerBase):
    """Push the worktree branch and open the pull request, with no transaction open.

    Two callers: the async ``execute_ship`` after ``ship()`` committed ``PR_OPENED``, and
    ``pr create --sync`` before it commits ``ship()`` + ``request_review()``.
    """

    def __init__(self, ticket: "Ticket", *, title_override: str = "") -> None:
        self.ticket = ticket
        self.title_override = title_override
        self.opened_pr_url = ""
        self.opened_pr_branch = ""
        self.opened_pr_verified = False

    def run(self) -> RunnerResult:
        ticket = self.ticket
        extra = cast("TicketExtra", ticket.extra or {})

        worktree = self._worktree_to_ship(ticket, extra)
        if isinstance(worktree, RunnerResult):
            return worktree

        repo_path = worktree.checkout_path

        host = self._resolve_host(repo_path, ticket.overlay or None)
        if isinstance(host, RunnerResult):
            return host

        # The DB-recorded branch is minted as ``<N>-ticket`` at
        # ``workspace ticket`` time; agents then rename the git branch to the
        # ``<N>-<type>-<desc>`` convention. Ship the worktree's ACTUAL current
        # git branch — that is what exists in the worktree — and reconcile the
        # stale DB rows so the worktree↔branch mapping stops desyncing.
        # (Minting the convention name upfront — option 1 — is a separate
        # design decision deliberately left out of this fix.)
        try:
            branch = resolve_and_reconcile_branch(ticket, worktree, repo_path)
        except ShipBranchRefusedError as exc:
            return RunnerResult(ok=False, detail=str(exc))

        if adoption := adopt_recorded_pr_url(ticket, host, extra, branch, repo_path=repo_path):
            return adoption

        # A ticket can span multiple PRs (one branch per workstream). Refuse to re-open
        # a PR for a branch already landed on base — that is the stale-row symptom (a
        # junk duplicate of merged work). Judged by the three-layer CONTENT classifier,
        # not the ancestor test alone; a squash-merge rewrites the branch's shas, so the
        # branch is no ancestor of base. Inconclusive stays NOT-landed and ship proceeds
        # — a wrongly-refused PR strands work, while a wrongly-opened one is a visible
        # duplicate. Same reason the content must still be PRESENT on base: a revert, or
        # a re-edit of the same region, ships rather than refuses.
        if branch_is_landed(repo_path, branch):
            self._clear_invoking_branch(ticket, extra)
            return RunnerResult(
                ok=False, detail=f"branch {branch!r} is already merged into base — refusing duplicate PR"
            )

        return self._push_and_open(ticket, extra, host, repo_path, branch)

    @staticmethod
    def _worktree_to_ship(ticket: "Ticket", extra: "TicketExtra") -> "Worktree | RunnerResult":
        try:
            worktree = resolve_ship_worktree(ticket, extra)
        except ShipWorktreeAmbiguousError as exc:
            return RunnerResult(ok=False, detail=str(exc))
        return worktree or RunnerResult(ok=False, detail="no worktree on ticket")

    def _push_and_open(
        self,
        ticket: "Ticket",
        extra: "TicketExtra",
        host: "CodeHostBackend",
        repo_path: str,
        branch: str,
    ) -> RunnerResult:
        """Scan the completed PR, then fence both outward writes.

        The fleet-claim fence (:meth:`_fleet_claim_lost`) is checked before spec construction and immediately
        before each outward write. The push sends the commit read before the checks, so a commit landing during
        them is never pushed unchecked.
        """
        checked = BranchRef(branch)
        if not (tip := local_tip(repo=repo_path, ref=checked.qualified)):
            return RunnerResult(ok=False, detail=f"the tip of {branch!r} could not be read, so nothing is pushed")
        try:
            hooks = (overlay.warn_before_push for overlay in get_all_overlays().values())
            warn_before_push = next((hook for hook in hooks if hook is not None), None)
        except ImproperlyConfigured:
            warn_before_push = None
        if warn_before_push is not None:
            warn_before_push(repo=repo_path, remote="origin", branch=branch)

        # Re-check against the live target before an async worker pushes.
        currency_error = self._check_branch_currency(ticket, repo_path, branch)
        refusal = (
            RunnerResult(ok=False, detail=currency_error)
            if currency_error is not None
            else self._refusal_before_outward_write(ticket, host, repo_path, branch)
        )
        if refusal is None:
            refusal = self._fleet_claim_lost(repo_path)
        if refusal is not None:
            return refusal

        spec = self.build_pr_spec(
            ticket, host, PrSpecContext(repo_path, branch, extra), title_override=self.title_override
        )
        unpublishable = pr_publication_refusal(
            title=spec.title, description=spec.description, remote=git.remote_url(repo=repo_path)
        )
        fence = RunnerResult(ok=False, detail=unpublishable) if unpublishable else self._fleet_claim_lost(repo_path)
        if fence is not None:
            return fence

        pushed = push_branch(repo=repo_path, remote="origin", branch=checked.pinned(tip), ship_opens_pr=True)
        if not pushed.ok:
            return RunnerResult(ok=False, detail=f"push refused ({pushed.failure}): {pushed.detail}")
        # Re-fence immediately after the push, before ANY PR-open work — the push and
        # the create are two distinct outward writes and the claim can be lost between.
        fence = self._fleet_claim_lost(repo_path)
        if fence is not None:
            return fence
        return self._open_pr_and_record(ticket, host, spec, push_only_hold=pushed.push_only_hold)

    @staticmethod
    def _refusal_before_outward_write(
        ticket: "Ticket",
        host: "CodeHostBackend",
        repo_path: str,
        branch: str,
    ) -> "RunnerResult | None":
        """The PR-budget / debt-delta refusals, reached BEFORE any outward write.

        THE chokepoint both the interactive ``pr create`` async worker and the
        autonomous loop's task-driven ship converge on — the loop route reaches
        ``execute_ship`` without ``_run_ship_gates``, so without this the branch would
        ship un-gated. The budget is inert at its neutral default; a diff the debt
        check cannot read refuses as DID NOT RUN.

        The ORDERING is the contract, not an optimisation. Run after the push, these
        refusals answered "refused" for a branch already on the remote: the ship push skips
        the ``ensure-pr`` hook, so nothing owes its PR, and a branch on the pre-marker hook
        config has the hook open it, so the retry collided with "already exists".

        Stage 3: ``host`` is the repo's resolved code host, so the budget check sees a
        sibling fleet instance's live forge PR too.
        """
        if hold := pr_open_hold(ticket):
            return RunnerResult(ok=False, detail=f"{HELD_MERGE_REQUEST}{hold}")
        if scope_error := publication_refusal(Path(repo_path), branch, host=host):
            return RunnerResult(ok=False, detail=scope_error)
        expected_slug = git.remote_slug(repo=repo_path)
        if expected_slug:
            try:
                check_pr_budget(ticket, expected_slug, host=host, shipping_branch=branch)
            except PrBudgetExceededError as exc:
                return RunnerResult(ok=False, detail=str(exc))
        debt_error = evaluate_ship_diff_gates(ticket, repo_path)
        if debt_error is not None:
            return RunnerResult(ok=False, detail=debt_error)
        return None

    def _fleet_claim_lost(self, repo_path: str) -> "RunnerResult | None":
        """Refuse the outward write when this instance no longer holds the fleet claim.

        Re-verified immediately before BOTH the branch push and the PR-open (the two
        outward writes ``execute_ship`` makes), because the claim can be stolen in
        the async gap after the sync pre-ship gate. Inert when the ticket carries no
        fleet claim; a lost or unconfirmable claim fails CLOSED.
        """
        from teatree.core.fleet import wire

        loss = wire.ticket_claim_loss(self.ticket, repo_path)
        if loss is None:
            return None
        ref = self.ticket.ticket_number or self.ticket.pk
        return RunnerResult(ok=False, detail=f"fleet claim for ticket {ref} — aborting ship: {loss}")

    @staticmethod
    def _resolve_host(repo_path: str, overlay_name: str | None) -> "CodeHostBackend | RunnerResult":
        """Resolve the forge from *repo_path*'s actual origin host, or refuse structurally.

        Deriving the forge from the repo's origin refuses any other forge; an absent credential —
        and an author the forge would bar from approving its own MR — surface here, before any raw
        ``glab`` error.

        *overlay_name* is the shipping ticket's overlay: the worker runs this executor with
        several overlays registered and no ``T3_OVERLAY_NAME`` pin, so the ambient lookup
        would find no host there, or the host and credentials of another overlay. ``None``
        (a ticket that records no overlay) keeps the ambient resolution.
        """
        try:
            host = code_host_for_repo_from_overlay(repo_path, overlay_name)
        except BackendResolutionError as exc:
            refusal = authorized_pr_host(None, repo_path, generic=str(exc), overlay_name=overlay_name)
            return RunnerResult(ok=False, detail=str(refusal))
        checked = authorized_pr_host(host, repo_path, overlay_name=overlay_name)
        return RunnerResult(ok=False, detail=checked) if isinstance(checked, str) else checked

    def _open_pr_and_record(
        self,
        ticket: "Ticket",
        host: "CodeHostBackend",
        spec: PullRequestSpec,
        *,
        push_only_hold: str | None = None,
    ) -> RunnerResult:
        """Open the PR, verify the URL is present, and record it on the ticket.

        The completed PR text was checked before the branch push, so no privacy
        refusal can strand a pushed branch without a PR.

        Verify-by-re-read: a backend that returns a payload
        without a URL (or with the wrong field name) MUST surface as
        ``ok=False`` — otherwise the FSM advances to PR_OPENED with an empty
        ``pr_urls`` entry and downstream gates think no PR exists.
        ``web_url`` is the canonical key.
        """
        if scope_error := publication_refusal(Path(spec.repo), spec.branch, host=host):
            return RunnerResult(ok=False, detail=scope_error)
        ticket.refresh_from_db(fields=["extra"])  # the push itself may have recorded a hold on another instance
        if hold := pr_open_hold(ticket):
            return RunnerResult(ok=False, detail=f"{HELD_MERGE_REQUEST}{hold}")
        if isinstance(push_only_hold, str):
            return self._read_back_pushed_pr(host, spec, push_only_hold)
        pr = host.create_pr(spec)
        url = forge_pr_url(pr)
        if not url.startswith(("http://", "https://")):
            return RunnerResult(
                ok=False,
                detail=(f"host.create_pr returned no PR url (got {url!r}; payload keys={sorted(pr.keys())!r})"),
            )
        return self._record_opened_pr(ticket, host, spec, url)

    def _read_back_pushed_pr(self, host: "CodeHostBackend", spec: PullRequestSpec, held: str) -> RunnerResult:
        """A merge request only the push opens is read back off the forge and recorded, never posted over the API."""
        url = host.fetch_open_pr_url_for_branch(repo=spec.repo, branch=spec.branch)
        if url:
            return self._record_opened_pr(self.ticket, host, spec, url)
        listed = f"{HELD_MERGE_REQUEST}the forge to list the merge request its push opened"
        return RunnerResult(ok=False, detail=held or listed, retryable=not held)

    def _record_opened_pr(
        self, ticket: "Ticket", host: "CodeHostBackend", spec: PullRequestSpec, url: str
    ) -> RunnerResult:
        expected_slug = git.remote_slug(repo=spec.repo)
        # (a): verify the PR URL targets the expected repo.  A valid URL
        # for the *wrong* repo (e.g. a cross-project CI mirror mis-resolved by
        # the overlay) must not silently advance the FSM to ``review_requested``. The
        # slug is matched on ``/``-delimited boundaries — a bare substring test
        # accepted a ``<slug>-mirror`` repo's URL — and both forges put a route
        # segment after the repo (``/pull/N``, ``/-/merge_requests/N``), so the
        # trailing slash is always there to anchor against.
        if expected_slug and f"/{expected_slug}/" not in url:
            return RunnerResult(
                ok=False,
                detail=(
                    f"host.create_pr returned a PR url for the wrong repo "
                    f"(expected slug {expected_slug!r} not found in {url!r})"
                ),
            )
        self.opened_pr_url = url
        self.opened_pr_branch = spec.branch
        verified = verify_pr_exists(host, url)
        if not verified.is_open:
            if verified.confirmed:
                self.opened_pr_url = ""
            return RunnerResult(ok=False, detail=verified.open_refusal(url))
        self.opened_pr_verified = True
        self._record_pr_url(ticket, url, spec.branch)
        logger.info("Ship executor pushed %s and opened PR %s", spec.branch, url)
        return RunnerResult(ok=True, detail=url)

    def record_opened_pr(self) -> None:
        if self.opened_pr_url:
            if self.opened_pr_verified:
                self._record_pr_url(self.ticket, self.opened_pr_url, self.opened_pr_branch)
            else:
                record_unverified_pr_url(self.ticket, self.opened_pr_url, self.opened_pr_branch)

    @staticmethod
    def _check_branch_currency(
        ticket: "Ticket",
        repo_path: str,
        branch: str,
    ) -> str | None:
        """Defense-in-depth: refuse to push only on a real conflict.

        If ``origin/<target>`` advanced and the branch now *conflicts*
        with it, the loop escalates via a
        durable backlog entry (the worker cannot re-derive consent to
        mutate the working tree to resolve conflicts). A branch that is
        merely behind but conflict-free pushes fine — being behind is
        not a push blocker. ``sha_conflicts_with_target`` predicts the
        merge via ``git merge-tree`` without mutating the worktree, so
        this stays a non-mutating defense gate.

        The target is resolved through the shared
        :func:`~teatree.core.worktree.target_branch.resolve_target_branch` seam,
        so this re-check predicts against exactly the branch ``pr create``'s
        gate merged in and the PR will be opened against.
        """
        target = resolve_target_branch(ticket, repo_path)
        conflict = sha_conflicts_with_target(repo_path, branch, target)
        if conflict is None:
            return None
        # Record on the ticket so the orchestrator's backlog scanner
        # can pick this up — durable signal, not an ephemeral log.
        ticket.merge_extra(
            set_keys={
                "ship_branch_currency_blocker": {
                    "branch": branch,
                    "target": target,
                    "behind": conflict.behind_count,
                    "conflicting_paths": list(conflict.conflicting_paths),
                }
            },
        )
        paths_str = ", ".join(conflict.conflicting_paths) if conflict.conflicting_paths else "(see git status)"
        return (
            f"refusing to push: {branch!r} conflicts with {target} in: {paths_str} — "
            f"merge {target} into the branch, resolve the conflicts, then re-run `pr create`."
        )

    @staticmethod
    def _clear_invoking_branch(ticket: "Ticket", extra: "TicketExtra") -> None:
        if "ship_invoking_branch" in extra:
            # Locked read-modify-write of ``extra``.
            ticket.merge_extra(pop_keys=["ship_invoking_branch"])

    @staticmethod
    def build_pr_spec(
        ticket: "Ticket",
        host: "CodeHostBackend",
        context: "PrSpecContext",
        *,
        title_override: str = "",
    ) -> PullRequestSpec:
        repo_path, branch, _extra = context
        request = TextRequest.of(repo_path, branch, ticket, opening=True, title_override=title_override)
        overlay, text = request.overlay, ship_text(request)
        SentText(frozenset(text.paths), text.description).record(ticket, branch)
        warn_if_open_questions_missing(text.description)
        warn_if_owner_ratification_unbacked(text.description)
        warn_if_precheck_incomplete(text.description)
        return PullRequestSpec(
            repo=repo_path,
            branch=branch,
            title=text.title,
            description=text.description,
            target_branch=resolve_pr_target_branch(ticket, repo_slug=git.remote_slug(repo=repo_path)),
            labels=overlay_pr_labels(overlay),
            assignee=resolve_pr_assignee(host, repo=repo_path),
            reviewers=pr_reviewers_for_remote(overlay, git.remote_url(repo=repo_path)),
            draft=branch.startswith(DOCS_REFRESH_BRANCH_PREFIX),
        )

    @staticmethod
    def _record_pr_url(ticket: "Ticket", url: str, branch: str) -> None:
        # The ship's single-run hints are ship-owned, so they are cleared here
        # rather than in the shared writer the pre-push hook also calls.
        record_pr_url(ticket, url, branch, pop_keys=SHIP_HINT_KEYS)
