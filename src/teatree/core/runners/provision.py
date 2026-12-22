import logging
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, cast

from teatree.config import clone_root, worktree_root
from teatree.config.branch_namespace import ticket_dir_for, worktree_slot
from teatree.core.cleanup.cleanup_busy_guards import WorktreeBusyError, checkout_removal_lock
from teatree.core.modelkit.project_repo_identity import branch_for_repository
from teatree.core.models import Ticket, Worktree
from teatree.core.overlay_loader import get_overlay_for_ticket
from teatree.core.runners.base import RunnerBase, RunnerResult
from teatree.core.runners.provision_disposal import (
    ProvisioningSlot,
    clear_partial_checkout,
    placement_refusal,
    provisioning_proof_refusal,
    recorded_row,
    unique_slots,
)
from teatree.core.worktree.checkout_disposal import disposal_refusal
from teatree.core.worktree.checkout_gitdir import checkout_generation
from teatree.core.worktree.clone_paths import git_common_clone_dir
from teatree.core.worktree.clone_provision import ensure_clone
from teatree.core.worktree.clone_scan import find_clone_path
from teatree.core.worktree.mr_source_checkout import SourceCheckout
from teatree.core.worktree.target_branch import resolve_target_branch
from teatree.core.worktree.ticket_workspace import (
    TicketWorkspaceDivergenceError,
    assert_joins_ticket_workspace,
    publish_checkout,
    ticket_workspace_dir_or_refuse,
)
from teatree.core.worktree.venue import VenueObservation, observe
from teatree.core.worktree.venue_safe_registry import (
    Registration,
    WorkPresence,
    prune_worktrees,
    registrations,
    unsalvageable_work_state,
)
from teatree.core.worktree.worktree_paths import paths_match
from teatree.core.worktree.worktree_roots import CheckoutState, probe_checkout
from teatree.core.worktree.worktree_roots import recorded_checkout_is_live as _recorded_checkout_is_live
from teatree.core.worktree.worktree_roots import recorded_checkout_unreadable_reason as _unreadable_checkout_reason
from teatree.utils import git
from teatree.utils.git_guard import guard_repo_remote_slug, is_remote_project_path
from teatree.utils.run import CommandFailedError

if TYPE_CHECKING:
    from teatree.core.models.types import TicketExtra

logger = logging.getLogger(__name__)


def _clone_dir_from_worktree(worktree_path: str) -> Path | None:
    """The main clone backing an on-disk worktree, via its shared git dir.

    Delegates to the shared :func:`~teatree.core.worktree.clone_paths.git_common_clone_dir`
    so this seam and clone RESOLUTION cannot drift on what "the clone behind this
    worktree" means. Returns ``None`` when *worktree_path* is not a git worktree,
    so the adopt path falls back to the checkout itself.
    """
    return git_common_clone_dir(worktree_path)


@dataclass(frozen=True, slots=True)
class _LiveCheckout:
    """A recorded checkout git resolves here, reused as it stands with no network read."""

    repo_name: str
    path: str


@dataclass(frozen=True, slots=True)
class _RepoPlan:
    """A repo the preflight cleared: cut at *start_point*, or record the checkout at *adopt_path*."""

    repo_name: str
    branch: str
    clone: Path
    start_point: str = ""
    adopt_path: str = ""
    observed: tuple[object, ...] | None = None
    source: SourceCheckout | None = None


@dataclass(frozen=True, slots=True)
class _Refusal:
    reason: str
    retryable: bool = False


@dataclass(frozen=True, slots=True)
class _CheckoutCandidates:
    adopt_path: str
    recorded: _LiveCheckout | _Refusal | None
    source: SourceCheckout | None


def _recorded_plan(repo_name: str, existing: Worktree | None, clones_root: Path) -> _LiveCheckout | _Refusal | None:
    recorded = existing.worktree_path if existing else ""
    if not recorded:
        return None
    if probe_checkout(Path(recorded)) is CheckoutState.CHECKOUT:
        return _LiveCheckout(repo_name, recorded)
    if _recorded_checkout_is_live(recorded, clone=find_clone_path(clones_root, repo_name)):
        return _Refusal(f"{repo_name}: {_unreadable_checkout_reason(Path(recorded))}")
    return None


def _refused(refusals: list[_Refusal]) -> RunnerResult:
    """The whole ticket refused before anything was cut; retryable only when every refusal is."""
    for refusal in refusals:
        logger.error("%s", refusal.reason)
    return RunnerResult(
        ok=False,
        detail="refused before cutting any worktree — " + "; ".join(refusal.reason for refusal in refusals),
        retryable=all(refusal.retryable for refusal in refusals),
    )


def _tear_down_worktree(clone: str, wt_path: str, branch: str) -> None:
    """Force-remove a work-free worktree, prune the registration, drop a dangling branch.

    Only ever reached once the checkout has been PROVEN free of unpushed work (see
    :func:`~teatree.core.worktree.venue_safe_registry.unsalvageable_work_state`) or
    its directory is provably gone, so nothing recoverable is lost. The prune is what
    actually frees the branch — a registration whose dir was deleted still makes git
    refuse the branch as "already checked out" — and it is venue-gated, so a
    clone holding a registration this context cannot vouch for keeps its branch held
    rather than stranding somebody else's checkout.

    The branch ref is dropped with ``git branch -d`` (never ``-D``): git's own
    unmerged-branch guard is the unmerged-and-unreferenced check, so a branch still
    carrying commits is KEPT and the caller's recreate simply reuses it via the
    existing no-``-b`` retry. Deleting it when it IS merged is what lets a retry
    branch cleanly off the current default instead of resurrecting a stale tip.
    """
    if observe(Path(wt_path)) is VenueObservation.PRESENT:
        git.worktree_remove(clone, wt_path)
    prune_worktrees(clone)
    if branch:
        git.check(repo=clone, args=["branch", "-d", branch])


def _refuse_unclearable_leftover(leftover: Registration, work: WorkPresence, *, branch: str, wt_str: str) -> None:
    """Refuse the provision over a leftover that cannot be cleared — never destroy it, never adopt it.

    Reached only for a leftover OUTSIDE the scope's slot whose teardown could cost work:
    one carrying commits that exist on no remote, or one this context cannot READ.
    A checkout elsewhere is not one this ticket owns, even on its branch — claiming it is
    ``workspace ticket --adopt``'s job, run from inside it.
    """
    if work is WorkPresence.UNKNOWN:
        logger.error(
            "Cannot provision %s at %s: whether the leftover worktree at %s holds unpushed work could not "
            "be read here (its directory or git did not answer). Refusing to touch it — repair the "
            "checkout (`git status` in it shows why) or act from the context that resolves it.",
            branch,
            wt_str,
            leftover.path,
        )
    elif leftover.branch == branch:
        logger.error(
            "Cannot provision %s at %s: the branch is checked out at %s, outside this ticket's slot, and "
            "carries work that exists on no remote. Refusing to adopt a checkout this ticket does not own "
            "or to destroy it — push or salvage that work, or run `workspace ticket --adopt` from inside it.",
            branch,
            wt_str,
            leftover.path,
        )
    else:
        logger.error(
            "Cannot provision %s at %s: a worktree on branch %s is in the way and carries work that exists on "
            "no remote. Refusing to destroy it — push or salvage that work, then retry.",
            branch,
            wt_str,
            leftover.branch,
        )


def _reconcile_leftover_worktree(clone: Path, wt_path: Path, branch: str, *, ticket_id: int | None) -> str | None:
    """Make the scope's worktree slot creatable, or ADOPT what is already there.

    Provisioning must be idempotent. A prior attempt that failed DOWNSTREAM of
    ``git worktree add`` leaves the worktree and/or the branch behind; ``git worktree
    add`` then refuses the path (it exists) AND the branch (it is "already checked
    out"), so provision failed with "failed to create worktrees for: <repo>" and the
    ticket stayed at ``work_started`` forever — every retry hitting the identical wall.

    Three outcomes: the path to ADOPT (provisioning is then a no-op over an existing
    checkout), ``""`` when the slot is now clear for ``git worktree add``, or ``None``
    when the slot cannot be cleared and provisioning must not proceed.

    - a healthy registration at the expected path on the CORRECT branch → adopt it;
    - a registration whose directory is GONE → stale git admin; pruned, then recreate;
    - a leftover holding the branch at ANOTHER path, or one sitting at the expected
        path on the WRONG branch → torn down (guarded) and recreated;
    - a leftover outside the slot carrying work absent from every remote → refused:
        never destroyed, and never adopted even on the scope's branch — a checkout
        elsewhere is not one this ticket owns;
    - a leftover this context cannot READ — so whether it carries work is unknowable
        here — → refused, never adopted and never torn down;
    - anything standing in the slot that this context cannot prove disposable →
        refused.

    Every step that would REMOVE something asks
    :func:`~teatree.core.worktree.checkout_disposal.disposal_refusal` first. The
    registration survey below is scoped to *clone* as THIS context reaches it, so "git
    does not know about it" is a statement about the vantage point, not about the disk.
    """
    clone_str, wt_str = str(clone), str(wt_path)

    # A registration whose dir was deleted still holds its branch hostage. Prune
    # first so the survey below sees only registrations git will really enforce.
    if any(observe(Path(entry.path)) is not VenueObservation.PRESENT for entry in registrations(clone_str)):
        prune_worktrees(clone_str)

    leftovers = [entry for entry in registrations(clone_str) if not paths_match(entry.path, clone_str)]
    at_path = next((entry for entry in leftovers if paths_match(entry.path, wt_str)), None)
    on_branch = next((entry for entry in leftovers if entry.branch == branch), None)

    if at_path is not None and at_path.branch == branch:
        if probe_checkout(wt_path) is not CheckoutState.CHECKOUT:
            logger.error("Cannot provision %s at %s: %s", branch, wt_str, _unreadable_checkout_reason(wt_path))
            return None
        logger.info("Adopting the existing worktree for %s at %s (idempotent re-provision)", branch, wt_str)
        return wt_str

    for leftover in (at_path, on_branch):
        if leftover is None:
            continue
        work = unsalvageable_work_state(leftover.path)
        if work is not WorkPresence.NONE:
            _refuse_unclearable_leftover(leftover, work, branch=branch, wt_str=wt_str)
            return None
        if refusal := provisioning_proof_refusal(clone, Path(leftover.path), leftover.branch):
            logger.error("Cannot provision %s at %s: %s", branch, wt_str, refusal)
            return None
        logger.warning(
            "Cleaning up a broken leftover worktree at %s (branch %s) before provisioning %s at %s",
            leftover.path,
            leftover.branch or "(detached)",
            branch,
            wt_str,
        )
        with checkout_removal_lock(Path(leftover.path)):
            if refusal := disposal_refusal(Path(leftover.path), clone=clone, requesting_ticket_id=ticket_id):
                logger.error("Cannot provision %s at %s: %s", branch, wt_str, refusal)
                return None
            _tear_down_worktree(clone_str, leftover.path, leftover.branch)

    # A directory that never claimed to be a checkout — a prior ``git worktree add``
    # that died before writing its ``.git`` entry — still blocks the add, and is the
    # one thing this context can prove holds no history of its own.
    refusal = clear_partial_checkout(clone, wt_path, branch, ticket_id=ticket_id)
    if refusal:
        logger.error("Cannot provision %s at %s: %s", branch, wt_str, refusal)
    return None if refusal else ""


class WorktreeProvisioner(RunnerBase):
    """Create the per-repo git worktrees for a WORK_STARTED ticket.

    Reads ``ticket.repos`` and ``ticket.extra['branch']`` (set by the CLI at
    scope time) and materialises one ``Worktree`` row + on-disk git worktree
    per repo. Idempotent: re-running over an existing layout is a no-op.

    A ticket whose repos live on DIFFERENT branches maps each repo to its
    own branch in ``ticket.extra['branches']`` (repo → branch); a repo absent
    from the map falls back to ``extra['branch']``. Every repo provisions as a
    SIBLING in one dir even when the repos are on split per-repo branches — this
    is what lets an e2e / workspace-ticket stack compose split branches together.

    The ticket dir is normally ``<workspace>/<extra['branch']>``, but when the
    ticket ALREADY has materialised worktrees (a repo added to an in-flight
    ticket via ``workspace ticket --repos --reason``) the dir is taken from the existing
    worktrees' shared parent so the added repo co-locates as a sibling — see
    ``_existing_ticket_dir``. This keeps an added FE next to the backend even
    when ``extra['branch']`` has drifted from the original dir name (the
    ``auto:<branch>`` ticket case).
    """

    def __init__(self, ticket: Ticket) -> None:
        self.ticket = ticket

    def run(self) -> RunnerResult:
        ticket = self.ticket
        repos = list(ticket.repos or [])
        if not repos:
            return RunnerResult(ok=False, detail="no repos on ticket", retryable=True)

        extra = cast("TicketExtra", ticket.extra or {})
        branch = extra.get("branch", "")
        if not branch:
            return RunnerResult(ok=False, detail="ticket.extra['branch'] not set — call scope() first")

        clone_root_path = clone_root()
        adopt = dict(extra.get("adopt") or {})

        # The ROOT comes from the TICKET's overlay: a container run resolves no ambient
        # overlay, drops the segment, and splits the ticket across two roots. A legacy
        # blank-overlay ticket has nothing to name, so ``or None`` keeps it ambient.
        try:
            ticket_dir = self._existing_ticket_dir(ticket) or ticket_dir_for(
                worktree_root(overlay=ticket.overlay or None), branch
            )
        except TicketWorkspaceDivergenceError as exc:
            logger.exception("Ticket workspace is already split")
            return RunnerResult(ok=False, detail=str(exc))
        recorded_worktrees = {worktree.repo_path: worktree for worktree in self.ticket.worktrees.order_by("-pk")}
        slots = unique_slots(ticket_dir, repos, adopt)
        recorded_plans = {
            repo_name: _recorded_plan(
                repo_name,
                recorded_row(recorded_worktrees, repo_name, slots.get(repo_name)),
                clone_root_path,
            )
            for repo_name in repos
        }
        cuts = any(repo not in adopt and recorded_plans[repo] is None for repo in repos)
        if cuts and (refusal := placement_refusal(ticket_dir, recorded_worktrees.values())):
            return refusal
        preflight = self._preflight_repositories(clone_root_path, extra, recorded_plans)
        if refusals := [outcome for outcome in preflight if isinstance(outcome, _Refusal)]:
            return _refused(refusals)

        if any(repo_name not in adopt for repo_name in repos):
            ticket_dir.mkdir(parents=True, exist_ok=True)
        plans = [outcome for outcome in preflight if not isinstance(outcome, _Refusal)]
        return self._cut(plans, ticket_dir, provisioned=dict(extra.get("provision") or {}))

    def _preflight_repositories(
        self, clones_root: Path, extra: "TicketExtra", recorded: dict[str, _LiveCheckout | _Refusal | None]
    ) -> list[_RepoPlan | _LiveCheckout | _Refusal]:
        source = SourceCheckout.for_ticket(self.ticket)
        source_repo = source.named_repository(self.ticket) if source is not None else ""
        if source is not None and not source_repo:
            return [_Refusal("the ticket does not name the merge request's source repository")]
        adopt = extra.get("adopt") or {}
        return [
            self._preflight(
                clones_root,
                name,
                branch_for_repository(extra, name),
                _CheckoutCandidates(adopt.get(name, ""), plan, source if name == source_repo else None),
            )
            for name, plan in recorded.items()
        ]

    def _cut(
        self, plans: list[_RepoPlan | _LiveCheckout], ticket_dir: Path, *, provisioned: dict[str, str]
    ) -> RunnerResult:
        """Phase two: materialise every preflighted repo; a failure here fails only that repo."""
        failed: list[str] = []
        divergence_detail = ""
        occupied = {
            Path(path).name
            for plan in plans
            if (path := plan.path if isinstance(plan, _LiveCheckout) else plan.adopt_path)
        }

        for plan in plans:
            if isinstance(plan, _LiveCheckout):
                provisioned[plan.repo_name] = plan.path
                continue
            slot = (
                Path(plan.adopt_path)
                if plan.adopt_path
                else worktree_slot(ticket_dir, plan.repo_name, occupied=occupied)
            )
            occupied.add(slot.name)
            try:
                wt_path = self._provision_repo(plan, slot)
            except TicketWorkspaceDivergenceError as exc:
                logger.exception("Candidate worktree would split the ticket workspace")
                divergence_detail = str(exc)
                break
            if wt_path is None:
                failed.append(plan.repo_name)
            else:
                provisioned[plan.repo_name] = wt_path

        # Locked read-modify-write of ``extra``.
        self.ticket.merge_extra(set_keys={"provision": provisioned})

        if divergence_detail:
            return RunnerResult(ok=False, detail=divergence_detail)
        if failed:
            return RunnerResult(ok=False, detail=f"failed to create worktrees for: {', '.join(failed)}")
        return RunnerResult(ok=True, detail=f"provisioned {len(provisioned)} worktree(s)")

    def _preflight(
        self,
        clones_root: Path,
        repo_name: str,
        branch: str,
        candidates: _CheckoutCandidates,
    ) -> _RepoPlan | _LiveCheckout | _Refusal:
        """Every check that can refuse *repo_name*, run before any directory, row or worktree exists.

        A checkout only the clone vouches for is refused: every git command run inside it fails.
        """
        adopt_path, recorded_plan = candidates.adopt_path, candidates.recorded
        if source := candidates.source:
            path = recorded_plan.path if isinstance(recorded_plan, _LiveCheckout) else adopt_path
            if not source.permits(branch, path):
                return _Refusal(f"{repo_name}: the checkout does not match the merge request source")
            if not path and recorded_plan is None:
                clone = source.clone_at_head(clones_root)
                if clone is None:
                    return _Refusal(
                        f"{repo_name}: cannot confirm the source branch at its recorded head", retryable=True
                    )
                return _RepoPlan(repo_name, branch, clone, start_point=source.head, source=source)
        if recorded_plan is not None:
            return recorded_plan

        if adopt_path:
            clone = find_clone_path(clones_root, repo_name) or _clone_dir_from_worktree(adopt_path)
            return _RepoPlan(
                repo_name,
                branch,
                clone=clone or Path(adopt_path),
                adopt_path=adopt_path,
                observed=checkout_generation(Path(adopt_path), None),
            )
        return self._plan_cut(clones_root, repo_name, branch)

    def _plan_cut(self, clones_root: Path, repo_name: str, branch: str) -> _RepoPlan | _Refusal:
        """The clone and the freshly fetched start point a new worktree for *repo_name* is cut from."""
        clone = ensure_clone(clones_root, repo_name, get_overlay_for_ticket(self.ticket))
        if clone is None:
            return _Refusal(
                f"No git clone found or creatable for {repo_name} under {clones_root} "
                f"(looked at {clones_root / repo_name} and one-level subdirs)"
            )
        # ``find_clone_path`` resolves by basename, so a sibling clone of the same name could be cut.
        if is_remote_project_path(repo_name):
            guard_repo_remote_slug(str(clone), repo_name)
        try:
            start_point = git.cut_start_point(str(clone), branch, base=resolve_target_branch(self.ticket, str(clone)))
        except git.NoStartPointError as exc:
            return _Refusal(f"{repo_name}: {exc}")
        except git.RemoteReadError as exc:
            return _Refusal(f"{repo_name}: cannot refresh from its remote: {exc}", retryable=True)
        return _RepoPlan(repo_name, branch, clone=clone, start_point=start_point)

    def _provision_repo(self, plan: _RepoPlan, slot: Path) -> str | None:
        """Materialise one preflighted repo's ``Worktree`` row + checkout; return its path or ``None``.

        On a failed checkout the just-created row is rolled back.
        """
        assert_joins_ticket_workspace(self.ticket, slot)

        # Read at the create, not the preflight: a duplicate repo entry or a concurrent provision records it mid-fetch.
        existing = recorded_row(
            {row.repo_path: row for row in self.ticket.worktrees.order_by("-pk")}, plan.repo_name, slot
        )
        if (
            existing
            and existing.worktree_path
            and not paths_match(slot, existing.worktree_path)
            and _recorded_plan(plan.repo_name, existing, clone_root()) is not None
        ):
            msg = f"A different checkout now occupies {plan.repo_name}: {existing.worktree_path}"
            raise TicketWorkspaceDivergenceError(msg)
        registration = ProvisioningSlot.take(self.ticket, plan.repo_name, plan.branch, slot, existing)
        try:
            if (created := self._create(plan, slot)) is None:
                registration.discard()
                return None
            wt_path, clone_path = created
            publish_checkout(
                registration.row, Path(wt_path), branch=plan.branch, clone=clone_path, observed=plan.observed
            )
        except Exception:
            registration.discard()
            raise
        return wt_path

    @staticmethod
    def _existing_ticket_dir(ticket: Ticket) -> Path | None:
        """Keep added repositories alongside the ticket's existing worktrees."""
        return ticket_workspace_dir_or_refuse(ticket)

    def _create(self, plan: _RepoPlan, wt_path: Path) -> tuple[str, Path] | None:
        """Run ``git worktree add`` for one preflighted repo, or record an adopted checkout.

        Returns ``(worktree_path, clone_path)`` on success or ``None`` on failure (a
        slot this context cannot clear, or ``git worktree add`` rejected the path).

        An adopted checkout already exists on disk (the operator ran ``workspace
        ticket --adopt`` from inside it), so its path is recorded verbatim — never
        ``git worktree add``, which would refuse the checked-out branch and create a
        second dir.
        """
        if plan.adopt_path:
            return plan.adopt_path, plan.clone

        # Reconcile whatever a prior failed attempt left behind BEFORE adding. A
        # leftover worktree/branch makes ``git worktree add`` refuse both the path and
        # the branch, which would leave the ticket at ``work_started``.
        try:
            slot = _reconcile_leftover_worktree(plan.clone, wt_path, plan.branch, ticket_id=self.ticket.pk)
        except (WorktreeBusyError, CommandFailedError) as exc:
            logger.warning("Cannot provision %s at %s: %s", plan.branch, wt_path, exc)
            return None
        if slot is None:
            return None
        if slot:
            return (slot, plan.clone) if plan.source is None or plan.source.matches_checkout(slot) else None

        return self._materialise(plan, wt_path)

    @staticmethod
    def _materialise(plan: _RepoPlan, wt_path: Path) -> tuple[str, Path] | None:
        """``git worktree add`` into a CLEARED slot, rolled back if a later step fails.

        A new branch starts at the preflight's freshly fetched start point; an existing
        local branch is checked out as it stands. Every step that runs after the
        checkout exists sits behind the one rollback boundary here, so a new step
        cannot be added without inheriting it.
        """
        repo, branch = str(plan.clone), plan.branch
        ok = git.worktree_add(repo, str(wt_path), branch, start_point=plan.start_point)
        if not ok and (
            plan.source is None
            or git.run(repo=repo, args=["rev-parse", "--verify", f"refs/heads/{branch}"]) == plan.start_point
        ):
            ok = git.worktree_add(repo, str(wt_path), branch, create_branch=False)
        if not ok:
            logger.warning("Failed to create worktree for %s at %s", plan.repo_name, wt_path)
            return None

        try:
            WorktreeProvisioner._finalize(plan.clone, wt_path)
        except Exception:
            # A step that fails AFTER the worktree exists must not strand it —
            # the leftover is exactly what refuses the next ``git worktree add``. The
            # checkout was created moments ago and carries no work, so tearing it down
            # is free and leaves the retry a clean slate. Fail the provision loudly:
            # a half-provisioned worktree is not a usable one.
            logger.exception(
                "Provision step failed after creating the worktree for %s at %s — tearing it down so the "
                "retry starts clean.",
                plan.repo_name,
                wt_path,
            )
            _tear_down_worktree(repo, str(wt_path), branch)
            return None

        return str(wt_path), plan.clone

    @staticmethod
    def _finalize(repo_path: Path, wt_path: Path) -> None:
        """The post-``worktree add`` steps. Raising here tears the new worktree back down.

        Kept separate from :meth:`_create` so every step that runs AFTER the checkout
        exists sits behind one rollback boundary — a new step cannot be added without
        inheriting the teardown-on-failure contract.
        """
        pv = repo_path / ".python-version"
        pv_dest = wt_path / ".python-version"
        if pv.is_file() and not pv_dest.exists():
            with suppress(OSError):
                pv_dest.symlink_to(pv)
