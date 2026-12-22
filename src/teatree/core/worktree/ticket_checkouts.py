"""The checkouts on disk a ticket's work can sit in, found by the issue number their directory names."""

import os
import re
import stat
from pathlib import Path
from typing import TYPE_CHECKING

from teatree.config import worktree_root
from teatree.core.worktree.worktree_roots import registered_worktree_roots

if TYPE_CHECKING:
    from teatree.core.models import Ticket


def names_issue_number(number: str, text: str) -> bool:
    return bool(number) and re.search(rf"(?<!\d){re.escape(number)}(?!\d)", text) is not None


def _has_git_metadata(path: Path) -> bool:
    try:
        (path / ".git").lstat()
    except FileNotFoundError:
        return False
    return True


def checkouts_under(root: Path, number: str) -> list[Path]:
    """The checkouts one or two levels under *root*; an unreadable dir named for *number* raises."""
    mode = root.stat().st_mode
    if not stat.S_ISDIR(mode):
        raise NotADirectoryError(root)
    paths = []
    for first in root.iterdir():
        if not first.is_dir():
            continue
        if _has_git_metadata(first):
            paths.append(first)
            continue
        try:
            paths.extend(child for child in first.iterdir() if child.is_dir() and _has_git_metadata(child))
        except OSError:
            if names_issue_number(number, first.name):
                raise
    return paths


def canonical_root(ticket: "Ticket") -> Path:
    return worktree_root(overlay=ticket.overlay)


def other_roots(ticket: "Ticket", canonical: Path) -> list[Path]:
    """The roots registered checkouts live in outside *canonical*: where a checkout cut by hand lands.

    A missing one is skipped: it is a stale row of another ticket, while a missing canonical root hides this one's.
    """
    if not ticket.pk:
        return []
    inside = Path(os.path.normpath(canonical))
    return [
        root
        for root in sorted(registered_worktree_roots())
        if not Path(os.path.normpath(root)).is_relative_to(inside) and root.is_dir()
    ]


def checkouts_of(ticket: "Ticket", number: str) -> list[tuple[Path, bool]]:
    """Each checkout under the ticket's roots once, and whether its path below its root names *number*."""
    canonical = Path(os.path.normpath(canonical_root(ticket)))
    found: dict[Path, bool] = {}
    for root in (canonical, *other_roots(ticket, canonical)):
        for path in checkouts_under(root, number):
            if path not in found and (root == canonical or not path.is_relative_to(canonical)):
                found[path] = names_issue_number(number, str(path.relative_to(root)))
    return list(found.items())


def named_checkouts(ticket: "Ticket") -> list[Path]:
    return [path for path, named in checkouts_of(ticket, ticket.issue_number) if named]
