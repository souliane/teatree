"""Stream D of the robustness plan: typed state reconciler.

Walks every state store teatree cares about — Django rows, git worktrees,
Postgres DBs, docker containers, env cache files — and returns
a ``Drift`` bundle enumerating what's out of sync.

Drift objects are typed (per-finding dataclass) so callers can inspect and
act without string-parsing a log.  ``t3 teatree workspace doctor`` is the
primary consumer; ``recover`` surfaces the drifted ticket pks via
``reconcile_all``.
"""

import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

from django.core.exceptions import ImproperlyConfigured

from teatree.config import clone_root, worktree_root
from teatree.config.branch_namespace import ticket_dir_for
from teatree.core.cleanup.reclaim_pressure import ARTIFACT_IDLE_DAYS
from teatree.core.gates.merge_evidence_gate import has_merge_audit_evidence
from teatree.core.modelkit.gate_registry import ORPHAN_DATABASES, get_resolver
from teatree.core.models import Ticket, Worktree
from teatree.core.worktree.branch_classification import RedundancyVerdict, branch_redundancy
from teatree.core.worktree.checkout_gitdir import never_a_ticket_checkout
from teatree.core.worktree.clone_paths import resolve_clone_path, stored_clone_path
from teatree.core.worktree.venue import VenueObservation, observe
from teatree.core.worktree.venue_safe_registry import venue_may_call_absent_dead
from teatree.core.worktree.worktree_collision import find_foreign_issue_worktrees
from teatree.core.worktree.worktree_env import compose_project, detect_drift, render_env_cache, worktree_pg_connection
from teatree.core.worktree.worktree_paths import paths_match
from teatree.utils import git
from teatree.utils.db import db_exists
from teatree.utils.git_default_branch import origin_default_branch_or_main
from teatree.utils.run import CommandFailedError, run_allowed_to_fail

# ── Findings ─────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class OrphanContainer:
    """Docker container that matches the worktree's compose prefix but no Worktree row claims it."""

    name: str


@dataclass(frozen=True, slots=True)
class OrphanDB:
    """Postgres database named like a worktree DB but with no backing Worktree row."""

    db_name: str


@dataclass(frozen=True, slots=True)
class StaleWorktreeDir:
    """Filesystem path that still contains a git worktree but no Worktree row."""

    path: Path


@dataclass(frozen=True, slots=True)
class MissingWorktreeDir:
    """Worktree row claims a path that no longer exists on disk."""

    worktree_pk: int
    path: Path


@dataclass(frozen=True, slots=True)
class StaleClonePath:
    """Worktree row records a ``clone_path`` that no longer resolves as a git checkout.

    Every redundancy probe runs against this path, and a probe that cannot read a
    repo answers the same as a branch holding nothing — so a stale value silently
    turns "unverifiable" into "redundant" for whoever reads the emit record.
    """

    worktree_pk: int
    path: Path


@dataclass(frozen=True, slots=True)
class MissingEnvCache:
    """Worktree is provisioned but the env cache file is not on disk."""

    worktree_pk: int
    cache_path: Path


@dataclass(frozen=True, slots=True)
class EnvCacheDrift:
    """Env cache file on disk differs from a fresh DB render."""

    worktree_pk: int
    cache_path: Path


@dataclass(frozen=True, slots=True)
class MissingDB:
    """Worktree row references a db_name that doesn't exist in Postgres."""

    worktree_pk: int
    db_name: str


@dataclass(frozen=True, slots=True)
class UnresolvableOverlay:
    """Worktree row references an overlay not installed in this environment.

    Surfacing-only: the overlay's docker/DB stores can't be reconciled without
    the overlay, but recording the finding keeps the sweep from aborting on the
    row — the overlay-independent checks still apply, and other tickets are
    still reconciled.
    """

    worktree_pk: int
    overlay: str
    reason: str


# ── Work-tracking-truth findings ───────────────────────
# The three drift classes the factory stayed blind to until a human asked:
# committed-but-unpushed, done-but-unmerged, and duplicate-scope. Each is built
# from an existing probe (``git.commits_absent_from_all_remotes`` /
# ``branch_redundancy`` / ``find_foreign_issue_worktrees``); ``workspace doctor``
# runs them on demand.


@dataclass(frozen=True, slots=True)
class UnpushedWork:
    """A live worktree carrying commits that exist on NO remote (committed-but-unpushed).

    ``shas`` are the ``"<sha> <subject>"`` lines from
    :func:`git.commits_absent_from_all_remotes`. ``probe_error`` is set instead
    when the pushed-state probe was inconclusive — a fail-closed finding (the
    worktree is surfaced, never assumed clean when it cannot be verified).
    """

    worktree_pk: int
    branch: str
    shas: list[str] = field(default_factory=list)
    probe_error: str = ""


@dataclass(frozen=True, slots=True)
class DoneButUnmerged:
    """A ticket in a done-claiming terminal state whose branch never merged.

    The ticket reads MERGED/RETRO_RECORDED/DELIVERED, yet no ``MergeAudit`` row
    records a merged SHA AND its branch is not provably upstream — the
    believe-done-what-isn't class (a ticket committed, tested, marked done, but
    left unpushed/unmerged).
    """

    ticket_pk: int
    branch: str
    reason: str


@dataclass(frozen=True, slots=True)
class DuplicateScope:
    """More than one worktree directory exists for the same issue scope.

    ``paths`` are the distinct ``<N>-*`` worktree dirs found for ``issue_number``
    (the ticket's own dir plus every foreign one) — the blind-redo class where two
    branches/worktrees serve one ticket-scope.
    """

    issue_number: str
    paths: list[Path] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class Drift:
    """Bundle of per-store findings for a ticket.

    ``has_drift`` is true when any list is non-empty.  Each field is the
    ordered list of typed findings; callers pattern-match to act.
    """

    ticket_pk: int
    orphan_containers: list[OrphanContainer] = field(default_factory=list)
    orphan_dbs: list[OrphanDB] = field(default_factory=list)
    stale_worktree_dirs: list[StaleWorktreeDir] = field(default_factory=list)
    missing_worktree_dirs: list[MissingWorktreeDir] = field(default_factory=list)
    stale_clone_paths: list[StaleClonePath] = field(default_factory=list)
    missing_env_caches: list[MissingEnvCache] = field(default_factory=list)
    env_cache_drifts: list[EnvCacheDrift] = field(default_factory=list)
    missing_dbs: list[MissingDB] = field(default_factory=list)
    unresolvable_overlays: list[UnresolvableOverlay] = field(default_factory=list)
    unpushed_work: list[UnpushedWork] = field(default_factory=list)
    done_but_unmerged: list[DoneButUnmerged] = field(default_factory=list)
    duplicate_scopes: list[DuplicateScope] = field(default_factory=list)
    never_checkouts: list[str] = field(default_factory=list)
    unmeasured: list[str] = field(default_factory=list)

    def sees_checkout(self, wt: Worktree, path: Path) -> bool:
        """Whether *path* is there; it is missing only where this venue may call it deleted, else not measured."""
        seen = observe(path)
        if seen is VenueObservation.PRESENT:
            return True
        if seen is VenueObservation.ABSENT and venue_may_call_absent_dead(path):
            self.missing_worktree_dirs.append(MissingWorktreeDir(worktree_pk=wt.pk, path=path))
        else:
            self.unmeasured.append(f"checkout of wt#{wt.pk} at {path} (this venue cannot see it)")
        return False

    @property
    def has_drift(self) -> bool:
        return any(
            (
                self.orphan_containers,
                self.orphan_dbs,
                self.stale_worktree_dirs,
                self.missing_worktree_dirs,
                self.stale_clone_paths,
                self.missing_env_caches,
                self.env_cache_drifts,
                self.missing_dbs,
                self.unresolvable_overlays,
                self.unpushed_work,
                self.done_but_unmerged,
                self.duplicate_scopes,
                self.never_checkouts,
                self.unmeasured,
            ),
        )

    def format(self) -> str:
        """Human-readable one-drift-per-line summary."""
        lines: list[str] = [
            *(f"orphan-container: {c.name}" for c in self.orphan_containers),
            *(f"orphan-db: {d.db_name}" for d in self.orphan_dbs),
            *(f"stale-worktree-dir: {d.path}" for d in self.stale_worktree_dirs),
            *(f"missing-worktree-dir: wt#{d.worktree_pk} {d.path}" for d in self.missing_worktree_dirs),
            *(f"stale-clone-path: wt#{d.worktree_pk} {d.path}" for d in self.stale_clone_paths),
            *(f"missing-env-cache: wt#{d.worktree_pk} {d.cache_path}" for d in self.missing_env_caches),
            *(f"env-cache-drift: wt#{d.worktree_pk} {d.cache_path}" for d in self.env_cache_drifts),
            *(f"missing-db: wt#{d.worktree_pk} {d.db_name}" for d in self.missing_dbs),
            *(
                f"unresolvable-overlay: wt#{u.worktree_pk} {u.overlay!r} ({u.reason})"
                for u in self.unresolvable_overlays
            ),
            *(f"unpushed-work: wt#{u.worktree_pk} {u.branch} ({_unpushed_detail(u)})" for u in self.unpushed_work),
            *(f"done-but-unmerged: ticket#{d.ticket_pk} {d.branch} — {d.reason}" for d in self.done_but_unmerged),
            *(
                f"duplicate-scope: issue {d.issue_number} at {', '.join(str(p) for p in d.paths)}"
                for d in self.duplicate_scopes
            ),
            *(
                f"never-a-checkout: {row}; `workspace release-dead-rows --apply` removes the row"
                for row in self.never_checkouts
            ),
            *(f"not-measured: {what}" for what in dict.fromkeys(self.unmeasured)),
        ]
        return "\n".join(lines) or "(no drift)"


def _unpushed_detail(finding: UnpushedWork) -> str:
    """One-line reason for an :class:`UnpushedWork` finding (commits vs probe error)."""
    if finding.shas:
        return f"{len(finding.shas)} commit(s) absent from all remotes"
    return f"pushed-state probe inconclusive: {finding.probe_error}"


# ── Per-store finders ────────────────────────────────────────────────


def _find_docker_containers(project_prefix: str) -> list[str] | None:
    """Names of the docker containers of *project_prefix*, running or stopped; ``None`` where no docker exists."""
    if not project_prefix:
        return []
    listing = ["docker", "ps", "-a", "--filter", f"label=com.docker.compose.project={project_prefix}"]
    try:
        result = run_allowed_to_fail([*listing, "--format", "{{.Names}}"], expected_codes=None)
    except FileNotFoundError:
        return None
    if result.returncode != 0:
        return []
    return [name.strip() for name in result.stdout.splitlines() if name.strip()]


def _find_worktree_paths_on_disk(repo_main: Path) -> set[str]:
    """Return the set of worktree paths reported by ``git worktree list`` for *repo_main*.

    A thin derivation of :func:`git.list_worktrees`, which raises when git cannot list. The
    :func:`git.is_git_checkout` guard answers a torn-down "hollow" directory with no paths.
    """
    if not git.is_git_checkout(repo_main):
        return set()
    return {str(record.path) for record in git.list_worktrees(str(repo_main))}


# ── Reconciler ───────────────────────────────────────────────────────


def _reconcile_worktree_row(drift: Drift, wt: Worktree) -> None:
    """Append findings for a single ``Worktree`` row to *drift*.

    The overlay-independent missing-dir check always runs. The overlay-dependent
    stores (env cache, DB, containers) are isolated: a row whose overlay is not
    installed in this environment degrades to an :class:`UnresolvableOverlay`
    finding instead of aborting the whole sweep.
    """
    extra = wt.extra or {}
    wt_path = Path(wt.worktree_path) if wt.worktree_path else None

    if wt_path and drift.sees_checkout(wt, wt_path) and (why := never_a_ticket_checkout(wt_path, wt.branch)):
        drift.never_checkouts.append(f"wt#{wt.pk} {why}")

    clone_path_str = extra.get("clone_path", "")
    if clone_path_str and stored_clone_path(wt) is None:
        drift.stale_clone_paths.append(StaleClonePath(worktree_pk=wt.pk, path=Path(clone_path_str)))

    try:
        _reconcile_overlay_dependent_stores(drift, wt)
    except ImproperlyConfigured as exc:
        drift.unresolvable_overlays.append(
            UnresolvableOverlay(worktree_pk=wt.pk, overlay=wt.overlay or wt.ticket.overlay, reason=str(exc)),
        )


def _reconcile_overlay_dependent_stores(drift: Drift, wt: Worktree) -> None:
    """Append findings whose detection needs the worktree's overlay (env cache, DB, containers)."""
    try:
        if render_env_cache(wt) is not None:
            drifted, cache_path = detect_drift(wt)
            if drifted and cache_path is not None:
                if cache_path.is_file():
                    drift.env_cache_drifts.append(EnvCacheDrift(worktree_pk=wt.pk, cache_path=cache_path))
                else:
                    drift.missing_env_caches.append(MissingEnvCache(worktree_pk=wt.pk, cache_path=cache_path))
    except PermissionError:
        drift.unmeasured.append(f"env cache of wt#{wt.pk} (this venue cannot read it)")

    if wt.db_name and wt.state != Worktree.State.CREATED:
        user, host, env = worktree_pg_connection(wt)
        try:
            db_present = db_exists(wt.db_name, user=user, host=host, env=env or None)
        except (CommandFailedError, FileNotFoundError):
            # A probe that could not reach the server is not evidence the DB is
            # gone — never report a live DB as missing drift.
            db_present = True
        if not db_present:
            drift.missing_dbs.append(MissingDB(worktree_pk=wt.pk, db_name=wt.db_name))

    if wt.state == Worktree.State.CREATED:
        names = _find_docker_containers(compose_project(wt))
        if names is None:
            drift.unmeasured.append("docker containers (this venue has no docker)")
        drift.orphan_containers.extend(OrphanContainer(name=n) for n in names or [])


def _collect_stale_worktree_dirs(
    drift: Drift, worktrees: list[Worktree], ticket: Ticket, clone_workspace: Path
) -> None:
    """Append :class:`StaleWorktreeDir` findings for unclaimed git worktrees."""
    stored_paths = [path for wt in worktrees if (path := wt.worktree_path)]
    # Anchor the ticket-number match on path segments so ``/9`` does not match ``/90``:
    # the number must be a whole segment, bounded by ``/`` or ``-`` (or the string
    # ends), never a substring of a longer number.
    ticket_anchor = re.compile(rf"(?:^|[/-]){re.escape(ticket.ticket_number)}(?:[-/]|$)")
    for wt in worktrees:
        repo_main = clone_workspace / wt.repo_path
        try:
            repo_main = resolve_clone_path(clone_workspace, wt) or repo_main
            on_disk = _find_worktree_paths_on_disk(repo_main)
        except (CommandFailedError, PermissionError):
            drift.unmeasured.append(f"the worktrees of {repo_main} (they could not be listed)")
            continue
        for path_str in on_disk:
            if paths_match(path_str, repo_main):
                continue
            already_tracked = any(paths_match(path_str, stored) for stored in stored_paths)
            if ticket_anchor.search(path_str) and not already_tracked:
                drift.stale_worktree_dirs.append(StaleWorktreeDir(path=Path(path_str)))


# ── Work-state finders ─────────────────────────────────

# States that CLAIM the work shipped: a branch of one of these that never merged
# is DoneButUnmerged drift. IGNORED is abandoned (its branch legitimately never
# merges), so it is excluded — flagging it would be a false positive.
_DONE_CLAIMING_STATES = frozenset(
    {Ticket.State.MERGED, Ticket.State.RETRO_RECORDED, Ticket.State.DELIVERED},
)


def _unpushed_work_for_worktree(wt: Worktree) -> UnpushedWork | None:
    """UnpushedWork when ``wt``'s HEAD carries commits absent from every remote.

    Probes the live checkout by ``HEAD`` (branch-drift / detached-HEAD safe).
    Fail-closed: an inconclusive probe (``git log`` error — corrupt repo, dangling
    ref) on a real worktree is surfaced with ``probe_error`` set, never a silent
    pass. A fully-pushed HEAD yields an empty list and no finding (no false
    positive on a clean tree). A path that is not a git working tree at all is
    skipped — it holds no commits that could be unpushed, and the infra reconcile
    (missing/stale dir) owns that case.
    """
    wt_path = wt.worktree_path
    try:
        if not wt_path or not Path(wt_path).is_dir():
            return None
    except OSError as exc:
        return UnpushedWork(worktree_pk=wt.pk, branch=wt.branch, probe_error=str(exc))
    if not git.check(repo=wt_path, args=["rev-parse", "--is-inside-work-tree"]):
        return None
    try:
        absent = git.commits_absent_from_all_remotes(wt_path, "HEAD")
    except CommandFailedError as exc:
        return UnpushedWork(worktree_pk=wt.pk, branch=wt.branch, probe_error=str(exc))
    if not absent:
        return None
    return UnpushedWork(worktree_pk=wt.pk, branch=wt.branch, shas=absent)


def _default_target_ref(repo: Path) -> str:
    """Resolve ``repo``'s real default branch as an ``origin/<default>`` ref.

    Fail-safe to ``origin/main`` on an unresolvable default — ``branch_redundancy``
    then fails closed (an unresolvable target makes ``git cherry`` inconclusive), so
    a wrong base keeps the conservative not-redundant verdict.
    """
    return origin_default_branch_or_main(str(repo))


@dataclass(frozen=True, slots=True)
class WorkStateScope:
    """``clone_workspace`` holds the clones the done-but-unmerged probe reads; ``worktree_workspace`` the checkouts."""

    clone_workspace: Path
    worktree_workspace: Path

    @classmethod
    def per_ticket(cls) -> "WorkStateScope":
        return cls(clone_workspace=clone_root(), worktree_workspace=worktree_root())


def _done_but_unmerged_for_ticket(
    ticket: Ticket, worktrees: list[Worktree], scope: WorkStateScope
) -> DoneButUnmerged | None:
    """DoneButUnmerged when a done-claiming ticket has no merge evidence and its branch is not upstream.

    Requires a probeable branch to prove the negative: a done-claiming ticket with no
    live worktree is skipped, since MergeAudit-absence alone is ambiguous for merges
    made without an audit. Any live branch that ``branch_redundancy`` proves upstream
    clears the ticket (it really merged, just without an audit row); a not-redundant OR
    inconclusive branch (fail-closed) is the finding.
    """
    if str(ticket.state) not in _DONE_CLAIMING_STATES:
        return None
    if has_merge_audit_evidence(ticket):
        return None
    verdicts: list[tuple[str, RedundancyVerdict]] = []
    for wt in worktrees:
        repo = resolve_clone_path(scope.clone_workspace, wt)
        if repo is None or not repo.is_dir():
            continue
        verdict = branch_redundancy(str(repo), wt.branch, _default_target_ref(repo))
        if verdict.redundant:
            return None
        verdicts.append((wt.branch, verdict))
    if not verdicts:
        return None
    branch, verdict = verdicts[0]
    if verdict.source == "inconclusive":
        reason = "no merge audit and branch merge-state inconclusive (fail-closed)"
    else:
        reason = f"no merge audit and branch has {len(verdict.unique_shas)} unmerged commit(s)"
    return DoneButUnmerged(ticket_pk=ticket.pk, branch=branch, reason=reason)


def _duplicate_scope_for_ticket(
    ticket: Ticket, worktrees: list[Worktree], scope: WorkStateScope
) -> DuplicateScope | None:
    """DuplicateScope when a second ``<N>-*`` worktree dir exists for the ticket's issue scope.

    ``find_foreign_issue_worktrees`` excludes the ticket's OWN issue dir, so a
    normal single-worktree ticket yields no foreign dir and no finding. A ticket
    with no known branch is skipped (no own-dir to exclude).
    """
    issue_number = ticket.ticket_number
    if not issue_number:
        return None
    branch = (ticket.extra or {}).get("branch") or (worktrees[0].branch if worktrees else "")
    if not branch:
        return None
    own = ticket_dir_for(scope.worktree_workspace, branch)
    foreign = find_foreign_issue_worktrees(issue_number, own_path=own, workspace_dir=scope.worktree_workspace)
    if not foreign:
        return None
    return DuplicateScope(issue_number=issue_number, paths=[own, *foreign])


def _collect_work_state_drift(drift: Drift, ticket: Ticket, worktrees: list[Worktree], scope: WorkStateScope) -> None:
    """Append the three work-tracking-truth findings for one ticket.

    Read-only: every finder SURFACES drift and never mutates — auto-push and
    auto-delete stay gated behind the destructive commands.
    """
    for wt in worktrees:
        finding = _unpushed_work_for_worktree(wt)
        if finding is not None:
            drift.unpushed_work.append(finding)
    done = _done_but_unmerged_for_ticket(ticket, worktrees, scope)
    if done is not None:
        drift.done_but_unmerged.append(done)
    dup = _duplicate_scope_for_ticket(ticket, worktrees, scope)
    if dup is not None:
        drift.duplicate_scopes.append(dup)


def reconcile_ticket(ticket: Ticket) -> Drift:
    """Walk every state store and return a typed ``Drift`` for *ticket*."""
    drift = Drift(ticket_pk=ticket.pk)
    scope = WorkStateScope.per_ticket()
    worktrees = list(Worktree.objects.for_ticket(ticket))

    for wt in worktrees:
        _reconcile_worktree_row(drift, wt)
    _collect_stale_worktree_dirs(drift, worktrees, ticket, scope.clone_workspace)
    _collect_work_state_drift(drift, ticket, worktrees, scope)
    return drift


# Global bucket for drift that belongs to no single ticket (orphan DBs whose
# owning row is already gone). ``0`` is never a real ticket pk.
_GLOBAL_DRIFT_KEY = 0


def find_orphan_dbs() -> list[OrphanDB] | None:
    """The leaked ``wt_*`` databases ``workspace doctor`` reports and ``--fix`` and ``clean-all`` drop.

    A teardown whose drop failed still deletes its row, so its database is named by nothing. Which of those may go is
    the database reclaim rule's: one whose name carries an open ticket, one a session uses and one younger than the
    idle window stay. ``[]`` on a box without ``psql``; ``None`` when the server cannot be listed.
    """
    if shutil.which("psql") is None:
        return []
    names = get_resolver(ORPHAN_DATABASES)(ARTIFACT_IDLE_DAYS)
    return None if names is None else [OrphanDB(db_name=name) for name in sorted(cast("list[str]", names))]


def reconcile_all() -> dict[int, Drift]:
    """Return a ``{ticket.pk: Drift}`` map for every ticket with drift.

    Orphan ``wt_*`` databases (no owning Worktree row) belong to no single ticket,
    so they are collected once and reported under the global sentinel key
    :data:`_GLOBAL_DRIFT_KEY`.
    """
    drifts: dict[int, Drift] = {}
    for ticket in Ticket.objects.all():
        drift = reconcile_ticket(ticket)
        if drift.has_drift:
            drifts[ticket.pk] = drift
    orphan_dbs = find_orphan_dbs()
    if orphan_dbs is None:
        unlisted = ["leaked worktree databases (the database server could not be listed)"]
        drifts[_GLOBAL_DRIFT_KEY] = Drift(ticket_pk=_GLOBAL_DRIFT_KEY, unmeasured=unlisted)
    elif orphan_dbs:
        drifts[_GLOBAL_DRIFT_KEY] = Drift(ticket_pk=_GLOBAL_DRIFT_KEY, orphan_dbs=orphan_dbs)
    return drifts
