"""A worker-like process for ``pr create``: several overlays registered, none pinned, git stubbed."""

import os
from collections.abc import Generator
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

from teatree import visual_qa
from teatree.core.backend_factory import reset_backend_caches
from teatree.core.management.commands._ship import checks as ship_checks
from teatree.core.models import Session, Ticket, Worktree
from teatree.core.overlay import OverlayBase

ANOTHER = "t3-another"
TEATREE = "t3-teatree"
CLOSES_SUBJECT = "Closes #12"


def shippable_ticket(overlay: str) -> Ticket:
    ticket = Ticket.objects.create(
        overlay=overlay,
        state=Ticket.State.SELF_REVIEWED,
        issue_url="https://github.com/acme/backend/issues/70",
    )
    session = Session.objects.create(overlay=overlay, ticket=ticket)
    for phase in ("testing", "reviewing", "retro"):
        session.visit_phase(phase)
    Worktree.objects.create(
        overlay=overlay,
        ticket=ticket,
        repo_path="/tmp/wt",
        branch="feature-x",
        extra={"worktree_path": "/tmp/wt"},
    )
    return ticket


@contextmanager
def two_overlay_worker(overlays: dict[str, OverlayBase], *, pinned: str = "") -> Generator[MagicMock]:
    """Register *overlays* with no ambient pin (or *pinned*), stub git, and spy on visual QA.

    The cwd tier is switched off so the test models the worker, whose cwd belongs to
    no overlay checkout; ``T3_OVERLAY_NAME`` is unset unless *pinned* names one.
    """

    def _discover() -> dict[str, OverlayBase]:
        return overlays

    _discover.cache_clear = lambda: None
    env = {"T3_OVERLAY_NAME": pinned} if pinned else {}
    reset_backend_caches()
    with (
        patch.dict("os.environ", env),
        patch("teatree.core.overlay_loader._discover_overlays", new=_discover),
        patch("teatree.utils.git.last_commit_message", return_value=(CLOSES_SUBJECT, "")),
        patch("teatree.utils.git.default_branch", return_value="main"),
        patch("teatree.utils.git.commit_messages", return_value=[]),
        patch.object(ship_checks, "run_e2e_mandatory_gate", return_value=None),
        patch("teatree.visual_qa.evaluate", wraps=visual_qa.evaluate) as evaluate,
    ):
        if not pinned:
            os.environ.pop("T3_OVERLAY_NAME", None)
        try:
            yield evaluate
        finally:
            reset_backend_caches()
