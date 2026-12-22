"""The branch a ticket's checkouts are cut on: the one remote branch carrying its number, else a new name.

A new name is the overlay's ``branch_name`` hook, else ``<number>-<slug>``.
"""

import logging
import re
from typing import TYPE_CHECKING

from django.core.exceptions import ImproperlyConfigured

from teatree.config.branch_namespace import automatic_branch, branch_prefix
from teatree.config.loader import clone_root
from teatree.core import overlay_loader
from teatree.core.task_parts.branches import is_part_branch
from teatree.core.worktree.clone_scan import find_clone_path
from teatree.utils.git_remote_ops import list_remote_refs

if TYPE_CHECKING:
    from teatree.core.models import Ticket

logger = logging.getLogger(__name__)


def slugify(text: str, max_length: int = 40) -> str:
    """Convert text to a URL-safe slug for branch names."""
    return re.sub(r"[^a-z0-9]+", "-", text.strip().lower()).strip("-")[:max_length]


def build_branch_name(repo_names: list[str], ticket_number: str, description: str) -> str:
    """Build the flat ``<number>-<slug>`` branch name; legacy initials/repo prefix dropped."""
    del repo_names
    try:
        hooks = (overlay.branch_name for overlay in overlay_loader.get_all_overlays().values())
        branch_name = next((hook for hook in hooks if hook is not None), None)
    except ImproperlyConfigured:
        branch_name = None
    if branch_name is not None:
        return branch_name(ticket_number=ticket_number, description=description)
    slug = slugify(description) if description else "ticket"
    return f"{ticket_number}-{slug}"


def first_branch(ticket: "Ticket", description: str) -> str:
    """The branch of a ticket that records none: the one remote branch that carries its number, else a new name."""
    carrying = _remote_branches_carrying(ticket)
    if len(carrying) == 1:
        return carrying.pop()
    return build_branch_name(list(ticket.repos or []), ticket.ticket_number, description)


def _remote_branches_carrying(ticket: "Ticket") -> set[str]:
    number = str(ticket.ticket_number)
    if not number.isdigit():
        return set()
    found: set[str] = set()
    for repo in ticket.repos or []:
        clone = find_clone_path(clone_root(), repo)
        heads = None if clone is None else list_remote_refs(str(clone)).heads
        if heads is None:
            logger.warning("Ticket %s: the remote branches of %s could not be read; none is adopted", ticket.pk, repo)
            continue
        found.update(name for name in heads if _carries(name, number))
    return found


def _carries(branch: str, number: str) -> bool:
    if is_part_branch(branch):
        return False
    if branch.startswith(branch_prefix()):
        return (automatic := automatic_branch(branch)) is not None and automatic["number"] == number
    return re.search(rf"(?:^|/){number}-", branch) is not None
