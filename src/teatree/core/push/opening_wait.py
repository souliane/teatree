"""What a branch's new pull request waits for: the one answer every route asks that opens one without shipping it."""

from teatree.core.forge_push_refs import BranchRef, local_tip
from teatree.core.forge_url import PlaceholderRow
from teatree.core.models import Worktree
from teatree.core.models.ticket_status import pr_open_hold, ship_checks_answer, standing_ship_refusal
from teatree.core.worktree.branch_owner import BranchOwnership
from teatree.quality.docs_scope import DOCS_REFRESH_BRANCH_PREFIX


def opening_wait(ownership: BranchOwnership) -> str:
    """The branch's unconfirmed owner, an admin's hold, or the ship checks of its commit; ``""`` when it may open."""
    if ownership.unresolved:
        return "its branch owner to be confirmed"
    if ownership.ticket is None:
        return ""
    return pr_open_hold(ownership.ticket) or (_ship_checks_wait(ownership.row) if ownership.row is not None else "")


def _ship_checks_wait(row: Worktree) -> str:
    """What the ship checks of *row*'s ticket still owe at its branch's commit; ``""`` once they passed it.

    Only the ship runs them (``_ship/checks.py``). The ``auto:`` ticket of a checkout never ships, and a documentation
    refresh is held to its own scope check instead.
    """
    if PlaceholderRow.holds(row.ticket.issue_url) or row.branch.startswith(DOCS_REFRESH_BRANCH_PREFIX):
        return ""
    head = local_tip(repo=row.checkout_path, ref=BranchRef(row.branch).qualified)
    if ship_checks_answer(row.ticket, head) is None:
        return f"the ship checks of {head[:12] or 'its commit'}, which the shipping of ticket {row.ticket_id} runs"
    refused = standing_ship_refusal(row.ticket, head)
    return f"what the ship checks of ticket {row.ticket_id} refused: {refused}" if refused else ""
