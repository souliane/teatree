"""The planning and coding work running on a ticket whose merge request is open, as lines for its status note."""

import re

from teatree.core.modelkit.phases import phase_spellings
from teatree.core.models import Task, Ticket

_WORK_SPELLINGS = (*phase_spellings("planning"), *phase_spellings("coding"))
_ISSUE_PREFIX = re.compile(r"(\d+)-")


def delivering_ticket(owning: Ticket | None, *, url: str, slug: str, source_branch: str) -> Ticket | None:
    """The ticket the keystone resolved, else the branch's issue ticket, else the author ticket keyed by the URL."""
    if owning is not None:
        return owning
    issue = _ISSUE_PREFIX.match(source_branch)
    if issue and (named := Ticket.objects.filter(repo_namespaced_key=f"{slug}#{issue[1]}").first()):
        return named
    return Ticket.objects.filter(issue_url=url, role=Ticket.Role.AUTHOR).first()


def work_in_flight(ticket: Ticket | None, head: str) -> tuple[str, ...]:
    if ticket is None:
        return ()
    tasks = Task.objects.filter(ticket=ticket, phase__in=_WORK_SPELLINGS, status__in=Task.Status.active())
    return tuple(
        f"{task.phase} task {task.pk} is {task.status}: a push from it moves the head and "
        f"voids the review, CLEAR and attestation recorded at {head[:8]}"
        for task in tasks.order_by("pk")
    )
