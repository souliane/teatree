"""Detect and guard against orphan branches.

An ORPHAN is a local branch that carries work not on the repo's default branch
(``origin/main``, ``origin/master``, or whatever ``refs/remotes/origin/HEAD``
points at — resolved per-repo) after subject-match, empty-delta and tree-equality
checks AND has no open PR on the remote. Orphans silently leak work: they
accumulate between weekly cleanups and are easy to miss when closing a session.

A branch whose three-dot delta against that base is EMPTY is never an orphan,
however far ahead the graph says it is: the pull request it would open carries
zero files, so it can leak no work and deliver none.

This module is the single source of truth used by the three enforcement
points that keep the no-orphan invariant:

- pre-push CLI (``t3 teatree pr ensure-pr``) — auto-create a PR before pushing an
    orphan so the branch has a tracking artifact from the first push.
- session-end hook — surface orphans in ``additionalContext`` so the agent
    sees them before the session closes.
- ``workspace ticket`` — warn before creating a new worktree when the
    workspace already contains orphans.
"""

import logging
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import dataclass
from enum import StrEnum

from django.db.models import QuerySet

from teatree.config import clone_root
from teatree.core.forge_pr_probe import find_open_pr_for_branch
from teatree.core.forge_push import VERIFY_TIMEOUT_SECONDS
from teatree.core.gates.forge_scan_index import active_branch_scan_index, branch_scan_scope
from teatree.core.models import Worktree
from teatree.core.worktree.branch_classification import _branch_tree_matches_squash, prefilter_branch_commits_by_subject
from teatree.core.worktree.branch_landed import content_landed_source, pr_from_branch_would_be_empty
from teatree.core.worktree.branch_subject_prefilter import SubjectPrefilterResult
from teatree.core.worktree.clone_paths import resolve_clone_path
from teatree.core.worktree.readiness import PROBE_WORKERS
from teatree.utils.git_default_branch import origin_default_branch_or_main
from teatree.utils.git_run import git_env_non_interactive, run_with_status
from teatree.utils.run import CommandFailedError, TimeoutExpired, redact_secrets
from teatree.utils.thread_db import close_thread_db_connections

logger = logging.getLogger(__name__)


class BranchStatus(StrEnum):
    """Classification of a branch's sync state against the repo's default branch.

    ``PR_UNKNOWN`` is the can't-tell answer, deliberately NOT folded into either
    neighbour: the forge could not be read, so the branch is neither provably
    backed by an open PR nor provably owed one.

    ``EMPTY_DELTA`` is kept apart from ``SYNCED`` because it is a statement about
    the pull request rather than about the work: the branch may hold commits no
    layer can prove landed, yet the PR it would open shows zero files.

    ``BRANCH_MISSING`` identifies a stale worktree row whose local branch ref no
    longer exists. Workspace-wide scans report and skip it without hiding real
    git failures from the command boundary.

    ``REMOTE_UNKNOWN`` is an orphan whose ``origin`` could not be read (refused
    credential, timeout), so neither UNPUSHED nor PUSHED can be claimed; a push
    can still land through a distinct ``pushurl``, so the PR stays owed.
    """

    SYNCED = "synced"
    EMPTY_DELTA = "empty_delta"
    BRANCH_MISSING = "branch_missing"
    OPEN_PR = "open_pr"
    PR_UNKNOWN = "pr_unknown"
    UNPUSHED_ORPHAN = "unpushed_orphan"
    PUSHED_ORPHAN = "pushed_orphan"
    REMOTE_UNKNOWN = "remote_unknown"


#: ``PR_UNKNOWN`` is absent on purpose — an orphan claim asserts the forge holds no
#: PR, which an unreadable forge cannot support. The obligation is not dropped: the
#: pre-push gate owes a ``PendingPullRequest`` for that state instead.
_ORPHAN_STATUSES = frozenset({BranchStatus.UNPUSHED_ORPHAN, BranchStatus.PUSHED_ORPHAN, BranchStatus.REMOTE_UNKNOWN})


@dataclass(frozen=True)
class BranchReport:
    """Sync status of a single branch in a single repo."""

    repo: str
    branch: str
    status: BranchStatus
    ahead_count: int
    open_pr_url: str = ""

    @property
    def is_orphan(self) -> bool:
        return self.status in _ORPHAN_STATUSES


def _scan_target(repo: str) -> str:
    index = active_branch_scan_index()
    if index is None:
        return origin_default_branch_or_main(repo)
    return index.default_target(repo, lambda: origin_default_branch_or_main(repo))


def _commits_ahead(repo: str, branch: str, target: str) -> SubjectPrefilterResult:
    """A branch already merged into ``target`` has no commit ahead, which one listing per repo settles for all."""
    index = active_branch_scan_index()
    merged = None if index is None else index.merged_branches(repo, target)
    if merged is not None and branch in merged:
        return SubjectPrefilterResult()
    return prefilter_branch_commits_by_subject(repo, branch, target=target)


def _orphan_status_on_origin(repo: str, branch: str) -> BranchStatus:
    index = active_branch_scan_index()
    if index is not None:
        on_origin = index.origin_has_branch(repo, branch, timeout=VERIFY_TIMEOUT_SECONDS)
        if on_origin is None:
            return BranchStatus.REMOTE_UNKNOWN
        return BranchStatus.PUSHED_ORPHAN if on_origin else BranchStatus.UNPUSHED_ORPHAN
    try:
        result = run_with_status(
            repo=repo,
            args=["ls-remote", "--heads", "origin", f"refs/heads/{branch}"],
            env=git_env_non_interactive(),
            timeout=VERIFY_TIMEOUT_SECONDS,
        )
    except TimeoutExpired:
        logger.warning("orphan scan: origin did not answer for %s in %s — reporting remote_unknown", branch, repo)
        return BranchStatus.REMOTE_UNKNOWN
    if result.returncode != 0:
        logger.warning(
            "orphan scan: could not read origin for %s in %s (%s) — reporting remote_unknown",
            branch,
            repo,
            redact_secrets(result.stderr.strip()),
        )
        return BranchStatus.REMOTE_UNKNOWN
    return BranchStatus.PUSHED_ORPHAN if result.stdout.strip() else BranchStatus.UNPUSHED_ORPHAN


def _local_content_verdict(repo: str, branch: str, target: str, ahead: int) -> BranchReport | None:
    """The verdicts local content alone settles, or ``None`` when the forge must be asked.

    Both run before any forge read: neither costs a network round-trip, and an
    empty-delta branch deferred on an unreadable forge would owe an obligation
    the drain could never discharge.
    """
    if ahead == 0:
        return BranchReport(repo=repo, branch=branch, status=BranchStatus.SYNCED, ahead_count=0)
    if pr_from_branch_would_be_empty(repo, branch, target):
        return BranchReport(repo=repo, branch=branch, status=BranchStatus.EMPTY_DELTA, ahead_count=ahead)
    return None


def classify_branch(repo: str, branch: str) -> BranchReport:
    """Classify ``branch`` as synced, empty, open PR, unreadable, or orphan (unpushed / pushed).

    The content layers run BEFORE the unreadable verdict is returned: work already
    on the base owes nothing whatever the forge says, so an unreachable forge must
    not turn a settled branch into a pending question.

    :func:`_local_content_verdict` runs before the forge is consulted at all.
    """
    target = _scan_target(repo)
    classification = _commits_ahead(repo, branch, target)
    ahead = len(classification.genuinely_ahead)
    local = (
        BranchReport(repo=repo, branch=branch, status=BranchStatus.BRANCH_MISSING, ahead_count=0)
        if classification.branch_missing
        else _local_content_verdict(repo, branch, target, ahead)
    )
    if local is not None:
        return local

    if _branch_tree_matches_squash(repo, branch):
        return BranchReport(repo=repo, branch=branch, status=BranchStatus.SYNCED, ahead_count=ahead)

    probe = find_open_pr_for_branch(repo, branch)
    if probe.is_found:
        return BranchReport(
            repo=repo,
            branch=branch,
            status=BranchStatus.OPEN_PR,
            ahead_count=ahead,
            open_pr_url=probe.url,
        )

    # The last layer, because it is the only content-level one that is
    # path-independent. Every layer above compares paths, so a fix the base took
    # under a different path (a module split) reads as an orphan forever — the
    # obligation renews on every tick and its remedy opens a reverting PR.
    if content_landed_source(repo, branch, target):
        return BranchReport(repo=repo, branch=branch, status=BranchStatus.SYNCED, ahead_count=ahead)

    if probe.is_unknown:
        from django.core.exceptions import ImproperlyConfigured

        from teatree.core.overlay_loader import get_all_overlays

        try:
            hooks = (registered.branch_index for registered in get_all_overlays().values())
            branch_index = next(filter(None, hooks), None)
        except ImproperlyConfigured:
            branch_index = None
        if branch_index is None or not branch_index.warned_open_pr_failure(repo, branch):
            logger.warning("orphan scan: could not read %s's open-PR state in %s — reporting pr_unknown", branch, repo)
        return BranchReport(repo=repo, branch=branch, status=BranchStatus.PR_UNKNOWN, ahead_count=ahead)

    status = _orphan_status_on_origin(repo, branch)
    return BranchReport(repo=repo, branch=branch, status=status, ahead_count=ahead)


def _classify_closing_connections(key: tuple[str, str]) -> BranchReport:
    try:
        return classify_branch(*key)
    finally:
        close_thread_db_connections()


def find_orphans_in_workspace(
    *, rows: QuerySet | None = None, unreadable: list[str] | None = None
) -> list[BranchReport]:
    """Return orphan branches across all tracked worktrees in the workspace.

     Deduplicates by ``(repo, branch)`` — multiple Worktree rows sharing a
     branch produce a single report. A stale row whose branch ref is missing is
     reported and skipped. Other git failures propagate to the command boundary:
     corrupt or unreadable repositories must not be mistaken for harmless stale
     rows, nor may a failed scan silently allow intake to continue.

     ``rows`` narrows which Worktree rows are scanned — it is the CALLER's
     scoping decision, made per call site. The default stays ``.all()``:
     ``recover``'s data-loss audit must keep seeing terminal tickets'
     worktrees (scoping inside this function
     hid unpushed work from ``data_loss_risk``), while a latency-sensitive
     caller like ``warn_orphans`` narrows to ``Worktree.objects.active()``.
    Do not flip the default to satisfy a hot path; narrow at the
     caller instead.

     Distinct branches classify on at most PROBE_WORKERS workers; reports and errors
     remain in Worktree row order.

     A caller that passes *unreadable* is told, per row, which one git could not answer for, and the scan goes on
     with the others; without it the failure propagates as before.
    """
    workspace = clone_root()
    keys: list[tuple[str, str]] = []
    rows_by_key: dict[tuple[str, str], Worktree] = {}
    for wt in rows if rows is not None else Worktree.objects.all():
        repo_main = resolve_clone_path(workspace, wt)
        if repo_main is None or not repo_main.is_dir():
            continue
        keys.append((str(repo_main), wt.branch))
        rows_by_key.setdefault(keys[-1], wt)
    reports: list[BranchReport] = []
    from contextlib import nullcontext

    from django.core.exceptions import ImproperlyConfigured

    from teatree.core.overlay_loader import get_all_overlays

    try:
        hooks = (registered.branch_index for registered in get_all_overlays().values())
        branch_index = next(filter(None, hooks), None)
    except ImproperlyConfigured:
        branch_index = None
    with nullcontext() if branch_index is None else branch_index.scope(), branch_scan_scope():
        scan_context = copy_context()

        def classify_in_context(key: tuple[str, str]) -> BranchReport | None:
            try:
                return scan_context.copy().run(_classify_closing_connections, key)
            except CommandFailedError as exc:
                if unreadable is None:
                    raise
                row, failure = rows_by_key[key], redact_secrets(" ".join(str(exc).split()))
                unreadable.append(f"worktree row #{row.pk} at {key[0]} ({key[1]}): {failure}")
                return None

        with ThreadPoolExecutor(max_workers=PROBE_WORKERS) as pool:
            for report in filter(None, pool.map(classify_in_context, dict.fromkeys(keys))):
                if report.status is BranchStatus.BRANCH_MISSING:
                    logger.warning("orphan scan: branch missing for %s@%s — skipping", report.repo, report.branch)
                    continue
                if report.is_orphan:
                    reports.append(report)
    return reports
