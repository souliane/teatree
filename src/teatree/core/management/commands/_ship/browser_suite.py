"""How the project's browser suite answers for the page check where nothing can serve the branch's pages.

A run pod and the worker have a browser and no Docker, so the check has no pages to load there. The suite the instance
names in ``e2e_repos`` starts its own pages. Its green run at the branch's commit, posted where reviewers read it, shows
more than the check does, and for a visible change the merge already waits for exactly that run.
"""

from enum import StrEnum

from teatree.config import load_e2e_repos
from teatree.core.management.commands._ship.gates import remote_slug
from teatree.core.merge.ticket_gates import merge_waits_for_e2e
from teatree.core.models import Ticket, Worktree
from teatree.core.models.e2e_checkout_inputs import inputs_for_checkout
from teatree.core.overlay_loader import get_overlay


class BrowserSuite(StrEnum):
    #: A green run at the commit is posted.
    POSTED = "posted"
    #: The review request and the merge wait for that run, which needs the opened request to be posted on.
    OWED = "owed"

    @property
    def line(self) -> str:
        if self is BrowserSuite.POSTED:
            return "The browser suite ran green at this commit, and its evidence is posted."
        return (
            "No browser has looked at these pages yet. The browser suite's green run at this commit is owed: "
            "the review request and the merge wait until it is posted."
        )


def browser_suite_answer(ticket: Ticket, worktree: Worktree) -> BrowserSuite | None:
    """``None`` when the suite answers for nothing: none is named, or the merge would not wait for its run."""
    inputs = inputs_for_checkout(ticket, worktree.checkout_path, remote_slug(worktree.checkout_path))
    if not inputs.frontend:
        return None
    if inputs.evidence_serves(blocked_lifts=False):
        return BrowserSuite.POSTED
    named = get_overlay(ticket.overlay or None).get_e2e_config() or load_e2e_repos()
    return BrowserSuite.OWED if named and merge_waits_for_e2e() else None
