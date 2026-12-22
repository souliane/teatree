"""Branch / stash / orphan-DB cleanup helpers used by ``t3 workspace clean-all``.

Lives in its own module so :mod:`teatree.core.management.commands.workspace`
stays under the module-health LOC cap. Functions are kept private (``_``
prefix) because the only public surface is the ``clean-all`` subcommand.
"""

import logging
import shutil
from contextlib import nullcontext
from pathlib import Path
from typing import TYPE_CHECKING

from django.core.exceptions import ImproperlyConfigured

from teatree.config import clone_root
from teatree.core.cleanup import ticket_dirs
from teatree.core.cleanup.cleanup import _ref_captured_by_merge, _remote_tracking_ref_exists, cleanup_worktree
from teatree.core.cleanup.cleanup_busy_guards import (
    WorktreeBusyError,
    checkout_occupancy_reason,
    checkout_removal_lock,
    guard_live_worktree,
)
from teatree.core.cleanup.preview import preview_line
from teatree.core.cleanup.removal_proof import removal_refusal
from teatree.core.cleanup.working_tree_dirt import _worktree_clean as _clean_worktree
from teatree.core.models import Worktree
from teatree.core.worktree.branch_classification import (
    INCONCLUSIVE_SOURCE,
    _branch_tree_matches_squash,
    _forge_cli_available,
    branch_redundancy,
    is_squash_merged,
    reset_forge_probe_cache,
)
from teatree.core.worktree.branch_verdict import branch_landed_for_teardown
from teatree.core.worktree.broken_checkout import is_pure_ghost
from teatree.core.worktree.clone_paths import repair_stale_clone_path
from teatree.core.worktree.path_lookup import match_worktree_by_path
from teatree.core.worktree.reconcile import find_orphan_dbs
from teatree.core.worktree.venue_safe_registry import prune_worktrees, worktree_map
from teatree.core.worktree.worktree_env import write_env_cache
from teatree.utils import git
from teatree.utils.db import drop_db
from teatree.utils.default_branches import PROTECTED_BRANCHES
from teatree.utils.git_worktree import removal_failure
from teatree.utils.run import CommandFailedError, run_allowed_to_fail, run_checked

if TYPE_CHECKING:
    from teatree.core.worktree.reconcile import Drift, StaleClonePath


logger = logging.getLogger(__name__)
_worktree_clean = _clean_worktree


def _refuse_if_unpushed(repo: str, name: str, *, remote_ref_was_present: bool) -> str:
    """Return a refusal message when branch ``name`` has commits absent from all remotes.

    Defense in depth. ``_prune_squash_merged`` deletes a branch directly
    via ``git.branch_delete`` / ``git.worktree_remove``, bypassing the guarded
    teardown seam (``cleanup._raise_if_unpushed``) that ``Worktree``-row callers
    funnel through; that seam needs a ``Worktree`` instance this name-only path
    lacks, so the same primitive (``git.commits_absent_from_all_remotes``) is
    applied here directly.

    ``name`` is a local branch NAME resolvable in ``repo`` (the main clone), not
    the literal ``HEAD`` the cleanup seam probes: the only caller
    (``_prune_squash_merged`` via ``prune_branches``) enumerates names from
    ``git branch`` in this same ``repo`` after ``git worktree prune``.

    **Fetch precondition.** ``prune_branches`` runs ``git fetch --prune`` before
    reaching here, and samples ``remote_ref_was_present`` BEFORE that prune (a
    forge squash-merge leaves the source's tracking ref stale locally until the
    prune); a caller that has not fetched compares against a stale ``origin``.

    Genuinely squash-merged branches are not false-blocked: a positive merged
    signal (the pre-prune tracking ref, or the forge) AND a matching tree lets
    deletion proceed. A non-empty ``unpushed`` with NO merged-evidence means the
    commits exist on NO remote, so the branch is kept (tree equality alone
    is a false positive for a fully-reverted local branch). Fails closed: an
    inconclusive probe (``CommandFailedError``) refuses. Returns ``""`` when safe.
    """
    try:
        unpushed = git.commits_absent_from_all_remotes(repo, name)
    except CommandFailedError as exc:
        return (
            f"SKIPPED '{name}': could not verify the branch is pushed "
            f"(git probe failed: {exc}) — refusing to delete. Push the branch to keep the work."
        )
    if not unpushed:
        return ""
    if _ref_captured_by_merge(repo, name, name, remote_ref_was_present=remote_ref_was_present):
        return ""
    return (
        f"SKIPPED '{name}': {len(unpushed)} commit(s) on NO remote (data loss) — "
        f"refusing to delete. Push to a new branch to keep the work:\n  " + "\n  ".join(unpushed)
    )


def _prune_refusal(repo: str, name: str, wt_path: str, *, dry_run: bool) -> str:
    """Why the branch *name* and its checkout stay, or ``""`` when they may go."""
    from teatree.core.overlay_loader import first_offer

    if wt_path and (occupied := checkout_occupancy_reason(Path(wt_path))):
        return f"{wt_path}: not proven shipped — {occupied}"
    kept = f"keeping {wt_path or 'the branch'}"
    try:
        proof = first_offer(lambda overlay: overlay.cleanup_proof)
    except ImproperlyConfigured:
        return f"the overlay registry is unreadable, so the removal proof cannot be judged — {kept}"
    if proof is not None:
        unproven = proof.prune_refusal(repo, name, wt_path, dry_run=dry_run)
        return f"{unproven} — {kept}" if unproven else ""
    return removal_refusal(Path(wt_path), clone=Path(repo), sweep=True) if wt_path else ""


def _prune_squash_merged(
    repo: str, name: str, wt_map: dict[str, str], *, remote_ref_was_present: bool, dry_run: bool = False
) -> str:
    """Remove a confirmed squash-merged branch (and its worktree if linked).

    Reached only after :func:`is_squash_merged` proved the CURRENT tip landed, so
    a by-SHA unsynced pre-check here would only hold a squash-then-base-evolved
    branch forever.

    Honors the data-loss guard: even when the landed ladder says
    "clean", a branch whose commits are absent from every remote AND lacks
    merged-evidence is kept and a warning is returned — the safe default is
    never to destroy the only copy of work. ``remote_ref_was_present`` is the
    caller's pre-prune sample of ``origin/<name>``'s tracking ref, the
    forge-CLI-free squash-merge signal threaded into the guard.

    :func:`~teatree.core.cleanup.removal_proof.removal_refusal` says what must hold before anything is removed.
    """
    wt_path = wt_map.get(name, "")
    refusal = _refuse_if_unpushed(repo, name, remote_ref_was_present=remote_ref_was_present)
    if refusal:
        return f"{refusal} [checkout: {wt_path}]" if wt_path else refusal
    try:
        with nullcontext() if dry_run or not wt_path else checkout_removal_lock(Path(wt_path)):
            if held := _prune_refusal(repo, name, wt_path, dry_run=dry_run):
                return f"SKIPPED '{name}': {held}"
            label = f"squash-merged branch: {name}" + (f" [checkout: {wt_path}]" if wt_path else "")
            if dry_run:
                return preview_line(f"Prune {label}", dry_run=True)
            if wt_path:
                git.worktree_remove(repo, wt_path)
                prune_worktrees(repo)
            return _delete_branch(repo, name, f"Pruned {label}")
    except WorktreeBusyError as exc:
        return f"SKIPPED '{name}': {exc}"


class WorktreeReaper:
    """Workspace-scoped clean-all empty-ticket-dir pruning.

    Prunes the now-empty ticket dirs the done-worktree reaper leaves behind. The
    Worktree-row teardown itself is :func:`teatree.core.worktree.worktree_done.reap_done_worktrees`
    — the one consolidated done+redundant pass.
    """

    @staticmethod
    def genuinely_ahead_skip(repo: str, name: str, wt_path: str) -> str:
        """The SKIPPED line for a branch ahead of the default branch, or for one git could not compare."""
        target = f"origin/{git.default_branch(repo)}"
        try:
            unsynced = git.unsynced_commits(repo, name, target)
        except CommandFailedError as exc:
            return (
                f"SKIPPED '{name}': could not read whether it is ahead of {target} ({exc}) — keeping {wt_path}; "
                f"`git -C {repo} log {name} --not {target}` shows why"
            )
        if (
            unsynced
            and not _branch_tree_matches_squash(repo, name)
            and not branch_landed_for_teardown(repo, name, target)
        ):
            return f"SKIPPED '{name}': {len(unsynced)} commit(s) ahead of {target} — keeping {wt_path}"
        return ""

    def __init__(self, workspace: Path) -> None:
        self.workspace = workspace

    def remove_empty_ticket_dirs(self, *, dry_run: bool = False) -> list[str]:
        """Remove ticket dirs that are empty or hold only empty repo subdirs.

        A multi-repo ticket dir (``ac/1234/`` with empty ``backend/`` +
        ``frontend/`` left behind after the worktrees are reaped) is not empty
        itself, so the single-level ``not any(iterdir())`` check kept it. This
        prunes empty leaf subdirs first, then the ticket dir if it is now empty.
        A subdir holding any real file or nested content is left untouched.

        The per-overlay WORKTREE root (``config.worktree_root()``) is resolved
        purely — it is created at the point of USE (ticket provisioning), not by
        the getter — so a fresh setup may have no dir yet. A missing root is "no
        ticket dirs to prune", never a crash.
        """
        removed: list[str] = []
        if not self.workspace.is_dir():
            return removed
        for entry in self.workspace.iterdir():
            if not entry.is_dir():
                continue
            if dry_run:
                if set(entry.iterdir()) == set(ticket_dirs.empty_subfolders(entry)):
                    removed.append(preview_line(f"Remove empty dir: {entry.name}", dry_run=True))
                continue
            if ticket_dirs.remove_if_empty(entry):
                removed.append(f"Removed empty dir: {entry.name}")
        return removed


def _prune_gone_worktree(repo: str, name: str, wt_path: str, *, dry_run: bool = False) -> str:
    """Remove the working tree of a gone-remote branch, keeping the branch ref.

     A branch whose ``origin/<branch>`` ref was pruned (squash-merged + deleted on
     origin) never appears as an ancestor of ``origin/main`` — the squash creates a
     new SHA — so the merged-ancestor and ``[gone]``-marker passes leave its
     worktree behind. This closes that gap.

     The operation is **non-destructive of commits**: only the on-disk working
     tree is removed (``git worktree remove``); the branch ref is deliberately
     kept, so the worktree is fully recoverable with ``git worktree add <path>
     <branch>`` and no committed work can be lost even if the gone-remote
     classification were wrong. This is why the by-SHA ``_refuse_if_unpushed``
     data-loss guard (which protects branch-ref *deletion*, and which a
     squash-merged branch always trips because the squash is a new SHA) is not
     applied here — we never delete the ref. The only loss a clean removal could
     cause is uncommitted working-tree changes, which the clean check forbids.

     As defense-in-depth a clean worktree is still kept when its branch carries
     commits ahead of ``origin/main`` that are not captured by a squash-merge —
     active post-merge work in progress. The probe is conservative in the safe
     direction: when it cannot confirm the content is merged it keeps the
     worktree, never removes it.

     That probe is :func:`branch_landed_for_teardown`, not ``branch_redundancy``'s bare verdict:
    a git-local rung reads the delta's PRIOR appearance on the target, which a later
     commit over the same region does not erase. Keeping the ref does not make the loss free.

     Returns a one-line outcome — a removal, or a SKIPPED line when the worktree
     is kept (live work / uncommitted changes / genuinely-ahead work) or the
     removal failed.

     Liveness funnel: an OPPORTUNISTIC reaper must KEEP a
     worktree under live work, so this routes the row through
     :func:`guard_live_worktree` — the same liveness guard
     :func:`teatree.core.cleanup.cleanup.cleanup_worktree` fronts — before the removal. It
     deliberately does NOT call the full ``cleanup_worktree`` teardown, which would
     delete the branch ref this pass keeps for recoverability (and trip the
     data-loss refusal for a gone-remote squash branch with no forge CLI). A raw
     worktree with no ``Worktree`` row has no ticket liveness to consult.

    :func:`~teatree.core.cleanup.removal_proof.removal_refusal` says what must hold before anything is removed.
    """
    try:
        with nullcontext() if dry_run else checkout_removal_lock(Path(wt_path)):
            row = match_worktree_by_path(wt_path)
            if row is not None:
                guard_live_worktree(row, respect_liveness=True, force=False, checkout=Path(wt_path))
            if ahead := WorktreeReaper.genuinely_ahead_skip(repo, name, wt_path):
                return ahead
            if proof := removal_refusal(Path(wt_path), clone=Path(repo), row=row, sweep=True):
                if "changed or ignored file(s)" in proof:
                    return f"SKIPPED '{name}': worktree has uncommitted changes — {proof}"
                return f"SKIPPED '{name}': {proof}"
            if dry_run:
                return preview_line(
                    f"Remove gone-remote worktree (branch kept): {name} [checkout: {wt_path}]", dry_run=True
                )
            removed = git.worktree_remove(repo, wt_path)
            if removed:
                prune_worktrees(repo)
            return (
                f"Removed gone-remote worktree (branch kept): {name} [checkout: {wt_path}]"
                if removed
                else f"SKIPPED '{name}': {removal_failure(repo, wt_path)}"
            )
    except WorktreeBusyError as exc:
        return f"SKIPPED '{name}': {exc}"


def _prune_gone_remote_worktrees(
    repo: str, wt_map: dict[str, str], protected: set[str], *, dry_run: bool = False
) -> list[str]:
    """Reap worktrees of gone-remote branches; mark their refs protected.

    Worktree-linked branches whose ``origin/<branch>`` ref is gone (squash-merged
    + branch-deleted) are skipped by every branch-deletion pass — they have a live
    worktree. Reap the working tree (keep the branch ref) when it is clean and not
    genuinely ahead of ``origin/main``; otherwise keep both. Either way this pass
    is the authoritative handler for these branches, so it adds each one to
    ``protected`` (mutated in place): the later squash-merge pass would
    ``--force``-remove even a dirty worktree, and a reaped worktree is recoverable
    via ``git worktree add`` only while its ref survives.
    """
    cleaned: list[str] = []
    for name, wt_path in sorted(wt_map.items()):
        if name in protected or _remote_tracking_ref_exists(repo, name):
            continue
        cleaned.append(_prune_gone_worktree(repo, name, wt_path, dry_run=dry_run))
        protected.add(name)
    return cleaned


def _delete_branch(repo: str, name: str, success: str) -> str:
    return success if git.branch_delete(repo, name) else f"SKIPPED '{name}': git branch -D failed"


def _delete_branches(repo: str, names: list[str], skip: set[str], *, kind: str, dry_run: bool) -> list[str]:
    """Delete each branch in *names* not in *skip*, returning one outcome line apiece."""
    outcomes: list[str] = []
    for name in names:
        if name in skip:
            continue
        if dry_run:
            outcomes.append(preview_line(f"Prune {kind} branch: {name}", dry_run=True))
            continue
        outcomes.append(_delete_branch(repo, name, f"Pruned {kind} branch: {name}"))
    return outcomes


def prune_branches(repo: str, *, dry_run: bool = False) -> list[str]:
    """Delete local branches that are gone or merged, including squash-merged."""
    reset_forge_probe_cache()
    cleaned: list[str] = []
    # Sample the remote tracking refs BEFORE the prune removes the stale ones: a
    # branch's prior tracking-ref presence is the forge-CLI-free proof it was once
    # pushed, threaded into the data-loss guard below.
    pre_prune_remote = git.run(repo=repo, args=["for-each-ref", "--format=%(refname:short)", "refs/remotes/origin"])
    pre_prune_remote_branches = {
        line.removeprefix("origin/")
        for line in pre_prune_remote.splitlines()
        if line.strip() not in {"", "origin/HEAD"}
    }
    # Fail CLOSED on a failed refresh: every pass below (gone-branch detection,
    # --merged, the squash pass) presumes fresh remote-tracking refs, and against
    # stale ones they read unpushed work as shipped. Unknown remote state must
    # never authorise a branch deletion, so do nothing at all.
    if not git.fetch_all_prune(repo):
        return [f"SKIPPED branch prune for {repo}: could not refresh remote refs — nothing deleted"]
    # A branch is protected BECAUSE a checkout has it out, so sample that protection
    # BEFORE the prune — which withdraws a registration on a filesystem reading, and
    # would silently unprotect a checkout this venue merely cannot see.
    try:
        wt_map = worktree_map(repo)
        current = git.current_branch_strict(repo)
    except CommandFailedError as exc:
        return [f"SKIPPED branch prune for {repo}: its worktrees or current branch could not be read ({exc})"]
    wt_branches = set(wt_map)
    if refusal := prune_worktrees(repo):
        cleaned.append(f"SKIPPED `git worktree prune` for {repo}: {refusal}")

    default = git.default_branch(repo)
    protected = {current, default, *PROTECTED_BRANCHES}

    gone = [
        line.strip().removeprefix("* ").removeprefix("+ ").split()[0]
        for line in git.run(repo=repo, args=["branch", "-v", "--no-color"]).splitlines()
        if "[gone]" in line
    ]
    # `[gone]` names a deleted upstream, not landed content: a follow-up commit never pushed reads it too.
    landed_gone = [
        name for name in gone if name not in protected | wt_branches and branch_landed_for_teardown(repo, name)
    ]
    cleaned.extend(_delete_branches(repo, landed_gone, protected | wt_branches, kind="gone", dry_run=dry_run))

    cleaned.extend(_prune_gone_remote_worktrees(repo, wt_map, protected, dry_run=dry_run))

    merged = [
        line.strip().removeprefix("* ").removeprefix("+ ")
        for line in git.run(repo=repo, args=["branch", "--merged", f"origin/{default}", "--no-color"]).splitlines()
    ]
    cleaned.extend(_delete_branches(repo, merged, protected | wt_branches, kind="merged", dry_run=dry_run))

    all_branches = {
        line.strip().removeprefix("* ").removeprefix("+ ")
        for line in git.run(repo=repo, args=["branch", "--no-color"]).splitlines()
    }
    for name in sorted(all_branches - protected):
        if not is_squash_merged(repo, name, default):
            continue
        cleaned.append(
            _prune_squash_merged(
                repo,
                name,
                wt_map,
                remote_ref_was_present=name in pre_prune_remote_branches,
                dry_run=dry_run,
            )
        )

    remaining = {
        line.strip().removeprefix("* ").removeprefix("+ ")
        for line in git.run(repo=repo, args=["branch", "--no-color"]).splitlines()
    } - protected
    # Never a raw ``rev-list`` count: SHA reachability reports N "unpushed"
    # commits for every squash-merged branch by construction, so the number said
    # nothing about whether work is at risk. The kept line names what the landed
    # ladder could not prove instead.
    for name in sorted(remaining):
        verdict = branch_redundancy(repo, name, f"origin/{default}")
        if verdict.source == INCONCLUSIVE_SOURCE:
            cleaned.append(
                f"WARNING: branch '{name}' kept — content probe inconclusive; nothing verified, nothing deleted"
            )
        else:
            cleaned.append(
                f"WARNING: branch '{name}' kept — {len(verdict.unique_shas)} commit(s) whose content is "
                f"not provably on origin/{default} and no merged PR at its tip"
            )
    if remaining and not _forge_cli_available():
        cleaned.append(
            f"NOTE: forge rung unavailable (no gh/glab CLI) — merged-MR evidence could not be "
            f"consulted for {len(remaining)} kept branch(es); some may be reclaimable once a forge CLI is present"
        )

    return cleaned


# The Postgres client binaries the orphan-DB prune shells out to. A deployment
# with no Postgres client installed has neither, and
# ``subprocess`` answers a missing binary with ``FileNotFoundError`` — NOT a
# non-zero return code — which is precisely why the prune's ``returncode != 0``
# check below could not absorb it.
_PG_CLIENT_BINARIES = ("psql", "dropdb")


def _postgres_client_installed() -> bool:
    """Whether this deployment can talk to Postgres at all — the orphan-DB prune's gate.

    The ``wt_*`` databases the prune targets exist only where the worktree DB
    backend IS Postgres; such a deployment necessarily has the Postgres client on
    PATH, because the prune's own ``psql`` listing and ``dropdb`` removal are how
    those databases are managed. Their ABSENCE is therefore the signal that this
    box provisions no Postgres worktree databases and there is nothing to prune.
    Probing PATH (rather than shelling the binary and catching the crash) keeps
    the skip cheap and silent.
    """
    missing = [binary for binary in _PG_CLIENT_BINARIES if shutil.which(binary) is None]
    if not missing:
        return True
    logger.debug(
        "Skipping the Postgres orphan-database prune: %s not on PATH — this deployment provisions no "
        "Postgres worktree databases, so there are no orphan wt_* databases to drop. Every other "
        "clean-all pass is unaffected.",
        ", ".join(missing),
    )
    return False


def drop_orphan_databases(*, dry_run: bool = False) -> list[str]:
    """Drop the leaked worktree databases :func:`find_orphan_dbs` names under the reclaim rule.

    A no-op — never a crash — on a deployment with no Postgres client. Without the
    client ``psql`` raises ``FileNotFoundError``, which :func:`run_allowed_to_fail` does
    not convert into a non-zero exit. A missing Postgres client must not abort clean-all
    — the pass is skipped with a debug line and the remaining passes run to completion.
    """
    if not _postgres_client_installed():
        return []

    from teatree.utils.db import pg_env, pg_host, pg_user

    orphans = find_orphan_dbs()
    if orphans is None:
        # A listing that never ran proves nothing about what is out there, so say so instead of "no orphans".
        return ["Skipped: could not list databases on the worktree database server"]
    cleaned: list[str] = []
    for db_name in (orphan.db_name for orphan in orphans):
        if dry_run:
            cleaned.append(preview_line(f"Drop orphan database: {db_name}", dry_run=True))
            continue
        dropped = run_allowed_to_fail(
            ["dropdb", "-h", pg_host(), "-U", pg_user(), "--if-exists", db_name],
            env=pg_env(),
            expected_codes=None,
        )
        if dropped.returncode != 0:
            cleaned.append(
                f"Kept orphan database {db_name}: dropdb exited {dropped.returncode}: {dropped.stderr.strip()}"
            )
            continue
        cleaned.append(f"Dropped orphan database: {db_name}")
    return cleaned


def _teardown_dir_gone_row(row: Worktree, path: Path) -> str:
    """Tear a dir-gone ``Worktree`` row down for REAL, or keep it under the guards.

    A row left behind would pin its ``db_name`` and shield the per-worktree database
    from the orphan-DB reaper. Routes through :func:`cleanup_worktree` so every
    data-loss guard still applies: a surviving branch ref with unpushed commits or a
    live worktree keeps the row.

    A PURE ghost — dir gone, no local branch ref, no surviving registration — has
    positively nothing on disk to lose, so it tears down with ``force=True``:
    the probe on a nonexistent ref fails closed (it cannot prove commits
    shipped for a branch that never existed) and would otherwise pin the ghost
    forever. Anything short of that positive proof takes the fully-guarded path.

    The predicate is :func:`is_pure_ghost` — the SAME one the sweep reaper acts on,
    so `--fix` and `clean-all` can never drift into two standards for one deletion.
    """
    try:
        if is_pure_ghost(row, workspace=clone_root()):
            cleanup_worktree(row, force=True)
            return f"tore down ghost wt#{row.pk} (path gone: {path})"
        cleanup_worktree(row)
    except (WorktreeBusyError, RuntimeError, CommandFailedError) as guard:
        return f"kept wt#{row.pk} (path gone: {path}): {guard}"
    return f"tore down wt#{row.pk} (path gone: {path})"


def _repair_clone_path(stale: "StaleClonePath") -> str:
    """Point a row's ``clone_path`` back at a clone that exists, or report why it cannot.

    A row keeps its stale value when no clone is discoverable — it is the only
    surviving record of where the clone was, and the probes that read it already
    fail closed on an unresolvable one.
    """
    row = Worktree.objects.filter(pk=stale.worktree_pk).first()
    repaired = repair_stale_clone_path(clone_root(), row) if row is not None else None
    if repaired is None:
        return f"no clone found for wt#{stale.worktree_pk}; left {stale.path} recorded"
    return f"repaired clone_path wt#{stale.worktree_pk}: {stale.path} → {repaired}"


def _fix_drift(drift: "Drift") -> list[str]:
    """Apply reconciler fixes for one ticket's drift.

    Each fix uses :func:`run_checked` so failures surface — no silent
    swallow.  Called from ``t3 workspace doctor --fix``.
    """
    fixes: list[str] = []

    for c in drift.orphan_containers:
        run_checked(["docker", "rm", "-f", c.name])
        fixes.append(f"removed orphan container {c.name}")

    for d in drift.orphan_dbs:
        drop_db(d.db_name)
        fixes.append(f"dropped orphan DB {d.db_name}")

    for missing_wt in drift.missing_worktree_dirs:
        row = Worktree.objects.filter(pk=missing_wt.worktree_pk).first()
        if row is None:
            continue
        fixes.append(_teardown_dir_gone_row(row, missing_wt.path))

    fixes.extend(
        f"stale worktree dir {stale.path} — remove manually with `git worktree remove -f -f`"
        for stale in drift.stale_worktree_dirs
    )

    fixes.extend(_repair_clone_path(stale) for stale in drift.stale_clone_paths)

    # ``filter().first()`` (not ``get``): the dir-gone teardown above may have
    # already deleted the same row this finding references.
    for missing_cache in drift.missing_env_caches:
        wt = Worktree.objects.filter(pk=missing_cache.worktree_pk).first()
        if wt is None:
            continue
        write_env_cache(wt)
        fixes.append(f"regenerated env cache for wt#{missing_cache.worktree_pk}")

    for cache_drift in drift.env_cache_drifts:
        wt = Worktree.objects.filter(pk=cache_drift.worktree_pk).first()
        if wt is None:
            continue
        write_env_cache(wt)
        fixes.append(f"rewrote drifted env cache for wt#{cache_drift.worktree_pk}")

    fixes.extend(
        f"missing DB {m.db_name} for wt#{m.worktree_pk} — run `t3 <overlay> worktree provision` to re-provision"
        for m in drift.missing_dbs
    )

    fixes.extend(
        f"unresolvable overlay {u.overlay!r} on wt#{u.worktree_pk} — not installed here; "
        f"reinstall it or remove the row (its docker/DB can't be reconciled without the overlay)"
        for u in drift.unresolvable_overlays
    )

    return fixes
