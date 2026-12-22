"""A teardown's refusal over a clone it cannot see, and the removal of what the overlay stored for the worktree."""

import logging
from pathlib import Path
from typing import TYPE_CHECKING

from teatree.core.models import Worktree
from teatree.core.worktree.venue import VenueObservation
from teatree.utils.postgres_secret import remove_postgres_pass_entry

if TYPE_CHECKING:
    from teatree.core.overlay import OverlayBase

logger = logging.getLogger(__name__)


def missing_clone_refusal(worktree: Worktree, repo_main: Path, seen: VenueObservation) -> str:
    why = "does not exist" if seen is VenueObservation.ABSENT else "cannot be read from here"
    return (
        f"{worktree.repo_path} ({worktree.branch}): refused teardown — its clone {repo_main} {why}, so nothing "
        "about this ticket's work can be proven; its checkout, containers, database and row are kept. Restore "
        "the clone (or record its real path in the row's `clone_path`) and retry."
    )


def remove_overlay_pass_entry(overlay: "OverlayBase | None", worktree: Worktree, step_errors: list[str]) -> None:
    """Remove the worktree's postgres ``pass`` entry when the overlay opts in; no-op otherwise."""
    if overlay is None or overlay.config.teardown_removes_pass_entries is not True:
        return
    ticket = worktree.ticket
    if ticket is None:
        return
    try:
        # Keyed on the ticket pk (the canonical, unique key), matching
        # ``Worktree.pass_key`` the env render wrote into the cache.
        remove_postgres_pass_entry(ticket.pk)
    except Exception as exc:
        logger.exception("pass-entry removal failed for %s", worktree.repo_path)
        step_errors.append(f"pass-entry removal failed for ticket #{ticket.pk}: {exc}")
