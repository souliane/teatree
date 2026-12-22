"""Which recorded path may stand for ONE run's checkout.

A run's exit cleanup stops the processes working inside its checkout, so a recorded path
that holds other runs — the home directory, the clone or worktree root, the caller's own
working directory, a directory with another ticket's checkout under it — would make it
stop every run on the box. Such a path is never a checkout; callers skip it and say why.
"""

import os
from pathlib import Path

from django.apps import apps

from teatree.config.loader import clone_root
from teatree.core.invocation_cwd import standing_directory
from teatree.core.worktree.worktree_paths import _candidate_paths
from teatree.mount_identity import parsed_mount_table, read_mount_table


def container_path_reason(path: Path) -> str:
    """Why *path* is a directory holding many checkouts rather than one; ``""`` when it may be one."""
    if not path.is_absolute():
        return f"'{path}' is not an absolute path, so it would resolve against the caller's working directory"
    home = Path.home().resolve()
    target = path.resolve()
    containers = (
        ("the home directory", home),
        ("the clone root", clone_root().expanduser().resolve()),
        ("the worktree base", home / "workspace" / "t3-workspaces"),
    )
    return next(
        (f"{target} is or contains {label} {inner}" for label, inner in containers if inner.is_relative_to(target)),
        "",
    )


def run_scope_reason(checkout: Path) -> str:
    """:func:`container_path_reason`, plus a checkout holding the caller itself — the process-table-only guard."""
    if reason := container_path_reason(checkout):
        return reason
    try:
        caller_cwd = standing_directory().resolve()
    except OSError as exc:
        return f"the caller's working directory cannot be read ({exc})"
    target = checkout.resolve()
    if caller_cwd.is_relative_to(target):
        return f"{target} is or contains the caller's working directory {caller_cwd}"
    return ""


type RegisteredPaths = tuple[tuple[int, Path], ...]


def registered_paths() -> RegisteredPaths:
    """Each checkout and clone under its literal, resolved and verified mount spellings."""
    table = parsed_mount_table(read_mount_table())
    rows = apps.get_model("core", "Worktree").objects.only("ticket_id", "extra", "repo_path")
    return tuple(
        (row.ticket_id, Path(os.path.normpath(spelling)))
        for row in rows
        for path in (row.worktree_path, (row.extra or {}).get("clone_path", ""))
        if path and Path(path).is_absolute()
        for spelling in _candidate_paths(path, mount_table=table)
    )


def checkout_scope_refusal(checkout: Path, *, ticket_id: int, registered: RegisteredPaths | None = None) -> str:
    """:func:`container_path_reason`, then another ticket's registered checkout or clone at or under *checkout*."""
    if reason := container_path_reason(checkout):
        return reason
    spellings = {Path(os.path.normpath(checkout)), checkout.resolve()}
    for other_ticket, path in registered if registered is not None else registered_paths():
        for target in spellings:
            if path.is_relative_to(target) and (path != target or other_ticket != ticket_id):
                return f"{target} holds {path}, registered for ticket {other_ticket}"
    return ""


def run_exit_refusal(checkout: Path, *, ticket_id: int) -> str:
    """Every reason a run's exit must not scan *checkout* for its processes."""
    return run_scope_reason(checkout) or checkout_scope_refusal(checkout, ticket_id=ticket_id)


def path_under_root(root: Path, repo_name: str) -> Path | None:
    """``root / repo_name``, or ``None`` when it is absolute, starts with ``~``, has a ``..`` part or resolves outside.

    Leaving the root through a symlink is not intended: a clone linked in from elsewhere is not found or created.
    """
    name = Path(repo_name)
    if not repo_name.strip() or name.is_absolute() or repo_name.startswith("~") or ".." in name.parts:
        return None
    candidate = root / name
    return candidate if candidate.resolve().is_relative_to(root.resolve()) else None
