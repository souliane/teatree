"""The default-branch commits a ticket's need check saw; a claim reruns the check once a branch moved past them."""

from typing import TYPE_CHECKING

from teatree.core.modelkit.phases import CARD_SERVING_PHASES
from teatree.core.models.ticket_pre_start import decide_before_start
from teatree.core.models.ticket_wanted_record import WantedVerdict, forget_checked_facts, is_judged
from teatree.utils.git_default_branch import default_branch_or_empty
from teatree.utils.git_run import run

if TYPE_CHECKING:
    from teatree.core.models import Task, Ticket

SEEN_HEADS_KEY = "need_check_default_heads"


def _default_heads(ticket: "Ticket") -> dict[str, str]:
    heads: dict[str, str] = {}
    for row in ticket.worktrees.all():
        if not row.claims_a_path or row.is_stale:
            continue
        checkout = row.checkout_path
        branch = default_branch_or_empty(checkout)
        tip = run(repo=checkout, args=["rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{branch}"])
        if branch and tip:
            heads[row.repo_path] = tip
    return heads


def check_need(ticket: "Ticket") -> WantedVerdict | None:
    """Run the need check of *ticket* and record the default-branch commits it saw."""
    heads = _default_heads(ticket)
    verdict = decide_before_start(ticket)
    if verdict is not None:
        ticket.merge_extra(set_keys={SEEN_HEADS_KEY: heads})
    return verdict


def recheck_need_at_claim(task: "Task") -> bool:
    """Rerun the need check when a default branch left the commit the last check saw; whether it reran."""
    ticket = task.ticket
    seen = (ticket.extra or {}).get(SEEN_HEADS_KEY)
    if task.phase in CARD_SERVING_PHASES or not is_judged(ticket) or not isinstance(seen, dict) or not seen:
        return False
    now = _default_heads(ticket)
    if all(now.get(repo, tip) == tip for repo, tip in seen.items()):
        return False
    forget_checked_facts(ticket)
    check_need(ticket)
    return True
