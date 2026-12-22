"""The two non-git witnesses: the forge (open MR, merge record at the tip) and the task store (live work)."""

from django.db import DatabaseError

from teatree.core.forge_pr_probe import find_open_pr_for_branch
from teatree.core.models import Task, Ticket, Worktree
from teatree.core.work_disposition.evidence import ForgeFacts, LiveFacts
from teatree.core.worktree.branch_classification import forge_merged_tip_captured


def forge_facts(repo: str, branch: str) -> ForgeFacts:
    """Ask the forge through the shared probes; an unanswered probe leaves ``checked`` False."""
    probe = find_open_pr_for_branch(repo, branch)
    if probe.is_unknown:
        return ForgeFacts()
    return ForgeFacts(
        checked=True, open_mr_url=probe.url_or_empty(), merged_at_tip=forge_merged_tip_captured(repo, branch)
    )


def live_facts(branch: str) -> LiveFacts:
    """Active tasks and unfinished tickets of the worktree rows on *branch*; an unreadable store is unchecked."""
    try:
        owners = Worktree.objects.filter(branch=branch).values("ticket_id")
        active_tasks = Task.objects.filter(ticket_id__in=owners, status__in=Task.Status.active())
        active = tuple(active_tasks.values_list("pk", flat=True))
        finished = Ticket.finished_states()
        unfinished = tuple(
            str(row.ticket.ticket_number or row.ticket_id)
            for row in Worktree.objects.filter(branch=branch).select_related("ticket")
            if str(row.ticket.state) not in finished
        )
    except DatabaseError:
        return LiveFacts()
    return LiveFacts(checked=True, active_tasks=active, unfinished_tickets=unfinished)
