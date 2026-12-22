"""The PR text ``pr create`` previews and validates: what :func:`~teatree.core.review.mr_text.ship_text` composes."""

from typing import TypedDict

from teatree.core.merge.pr_assignee import overlay_pr_labels
from teatree.core.models import Ticket, Worktree
from teatree.core.overlay_loader import get_overlay_for_ticket
from teatree.core.review.mr_text import TextRequest, ship_text
from teatree.utils import git


class ShipDryRun(TypedDict):
    dry_run: bool
    repo: str
    branch: str
    title: str
    description: str
    labels: list[str]


class PrValidationError(TypedDict):
    error: str
    details: list[str]


def ship_preview(ticket: Ticket, worktree: Worktree, *, title: str = "") -> tuple[str, str, str]:
    """``(repo_path, title, description)`` the ship opens with: the same composer, so the preflight checks that text."""
    repo_path = worktree.checkout_path
    current = git.current_branch(repo=repo_path)
    branch = current if current not in {"", git.DETACHED_HEAD} else worktree.branch or ""
    text = ship_text(TextRequest.of(repo_path, branch, ticket, title_override=title))
    return repo_path, text.title, text.description


def ship_dry_run(ticket: Ticket, worktree: Worktree, *, title: str = "") -> ShipDryRun:
    repo_path, resolved_title, description = ship_preview(ticket, worktree, title=title)
    return ShipDryRun(
        dry_run=True,
        repo=repo_path,
        branch=worktree.branch,
        title=resolved_title,
        description=description,
        labels=overlay_pr_labels(get_overlay_for_ticket(ticket)),
    )


def validate_pr_metadata(ticket: Ticket, worktree: Worktree, *, title: str = "") -> PrValidationError | None:
    repo_path, resolved_title, description = ship_preview(ticket, worktree, title=title)
    overlay = get_overlay_for_ticket(ticket)
    validation = overlay.validate_pr(resolved_title, description, repo=git.remote_slug(repo=repo_path))
    if validation["errors"]:
        return PrValidationError(error="PR validation failed", details=validation["errors"])
    return None
