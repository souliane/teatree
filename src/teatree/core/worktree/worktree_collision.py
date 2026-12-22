"""Filesystem-evidence double-dispatch guard at the worktree-provisioning seam.

The delivery-ownership lease is a DB signal: it can only protect a
unit the DB knows about. When the DB has NO ticket for an issue — the loop's
issue-scanner raced the ``workspace ticket`` call, or a ticket write was lost —
the lease is blind, and two agents can provision a worktree for the same issue.

This guard works from filesystem evidence alone. The worktree directory for
issue ``N`` is deterministically named ``<N>-<slug>`` under ``$T3_WORKSPACE_DIR``
(``build_branch_name``: ``<ticket_number>-<slugified-title>``), so globbing
``<N>-*`` finds any existing worktree for the same issue regardless of the DB
state. A ``Worktree`` row whose materialised path sits under such a directory is
the corroborating DB signal. Both the loop-dispatch path and the hand-dispatch
path provision through the same ``workspace ticket`` seam, so one check covers
both.

The guard runs inside the ``workspace ticket`` transaction, keyed on
``Ticket.ticket_number`` (the same value that names the branch dir), so a refusal
ROLLS BACK the freshly-created ticket and leaves zero DB trace — no stranded
ticket for a unit someone else is already provisioning.
"""

from collections import defaultdict
from pathlib import Path

from teatree.config.branch_namespace import ticket_dir_for
from teatree.core.models import Ticket
from teatree.core.worktree.path_lookup import registered_checkouts
from teatree.core.worktree.worktree_paths import paths_match
from teatree.utils.url_slug import project_slug_from_ref


def _issue_dir_glob(issue_number: str) -> str:
    """Glob pattern matching every worktree dir for ``issue_number`` (``<N>-*``)."""
    return f"{issue_number}-*"


def find_foreign_issue_worktrees(
    issue_number: str,
    *,
    own_path: Path,
    workspace_dir: Path,
    issue_project: str = "",
) -> list[Path]:
    """Return existing worktree dirs for ``issue_number`` that are NOT ``own_path``.

    A non-empty result means someone may already be working issue ``issue_number``
    at a different path — the caller refuses unless the operator passes
    ``--take-over``. ``own_path`` (the directory THIS ticket would use) is always
    excluded so re-provisioning a ticket's own existing worktree is idempotent.

    Evidence is unioned from two sources, both keyed on the issue number.
    Filesystem: directories matching ``<N>-*`` directly under ``workspace_dir``
    — the primary signal, present even when the DB has no ticket (the exact
    blind spot the DB lease cannot cover). Worktree rows: ``Worktree`` rows
    whose materialised ``worktree_path`` lives inside a ``<N>-*`` directory —
    corroborates the filesystem and catches a row whose on-disk dir was pruned
    but the claim still stands.

    The ``<N>-*`` name carries the number but not the forge project, so issue 88
    of one repository and issue 88 of another share the glob. With
    ``issue_project`` (the project slug of the issue being provisioned), a dir
    whose every recorded owner is a ticket of ANOTHER project is not a
    collision. A dir no ticket records stays a collision: the filesystem alone
    cannot name its project.
    """
    foreign: dict[Path, None] = {}

    if workspace_dir.is_dir():
        for candidate in sorted(workspace_dir.glob(_issue_dir_glob(issue_number))):
            if candidate.is_dir() and not paths_match(candidate, own_path):
                foreign[candidate.resolve()] = None

    prefix = f"{issue_number}-"
    for row in registered_checkouts():
        if not (raw := row.worktree_path):
            continue
        issue_dir = _issue_dir_root(Path(raw).resolve(), workspace_dir.resolve())
        if issue_dir is not None and issue_dir.name.startswith(prefix) and not paths_match(issue_dir, own_path):
            foreign[issue_dir] = None

    if not issue_project or not foreign:
        return list(foreign)
    others = issue_dirs_of_other_projects(issue_number, issue_project=issue_project, workspace_dir=workspace_dir)
    return [path for path in foreign if path not in others]


def issue_dirs_of_other_projects(issue_number: str, *, issue_project: str, workspace_dir: Path) -> set[Path]:
    """``<N>-*`` dirs every recorded owner of which is a ticket of a project other than *issue_project*.

    Owners are the tickets carrying *issue_number*: the dir their branch names and
    the dirs their ``Worktree`` rows sit in. A ticket whose issue URL names no
    project makes its dir count as possibly this project's.
    """
    root = workspace_dir.resolve()
    owners: dict[Path, set[str]] = defaultdict(set)
    for ticket in Ticket.objects.filter(issue_number=issue_number).prefetch_related("worktrees"):
        project = project_slug_from_ref(ticket.issue_url).casefold()
        dirs: set[Path] = set()
        if branch := str((ticket.extra or {}).get("branch") or ""):
            dirs.add(ticket_dir_for(workspace_dir, branch).resolve())
        for worktree in ticket.worktrees.all():
            raw = worktree.worktree_path
            if raw and (issue_dir := _issue_dir_root(Path(raw).resolve(), root)) is not None:
                dirs.add(issue_dir)
        for issue_dir in dirs:
            owners[issue_dir].add(project)
    wanted = issue_project.casefold()
    return {issue_dir for issue_dir, projects in owners.items() if "" not in projects and wanted not in projects}


def _issue_dir_root(worktree_path: Path, workspace_dir: Path) -> Path | None:
    """Return the ``<N>-<slug>`` directory directly under ``workspace_dir`` that contains ``worktree_path``.

    A worktree's path is ``<workspace_dir>/<N>-<slug>/<repo>`` (multi-repo) or
    ``<workspace_dir>/<N>-<slug>`` itself. Walk up to the first ancestor whose
    parent is ``workspace_dir`` — that ancestor is the issue directory. Returns
    ``None`` when ``worktree_path`` is not under ``workspace_dir`` at all.
    """
    for ancestor in (worktree_path, *worktree_path.parents):
        if ancestor.parent == workspace_dir:
            return ancestor
    return None
