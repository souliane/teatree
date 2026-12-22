"""What a named piece of work is doing now, read by code: its merge request, its running task and the steps left.

A merge request a message links is looked up by its review.
"""

from dataclasses import dataclass

from teatree.core.checking_remaining import remaining_steps
from teatree.core.models import PullRequest, Task, Ticket
from teatree.core.models.ticket_review_admission import reviewer_tickets_by_ref
from teatree.url_classify import find_pr_urls
from teatree.utils.pr_ref import PrRef
from teatree.utils.url_slug import pr_ref_from_url

_WORKING = (Task.Status.CLAIMED, Task.Status.PENDING)


@dataclass(frozen=True, slots=True)
class WorkState:
    has_pull_request: bool
    running: Task | None


def work_states(tickets: list[Ticket]) -> dict[int, WorkState]:
    ids = [ticket.pk for ticket in tickets]
    with_pull_request = set(PullRequest.objects.filter(ticket_id__in=ids).values_list("ticket_id", flat=True))
    running: dict[int, Task] = {}
    for task in Task.objects.filter(ticket_id__in=ids, status__in=_WORKING).order_by("-status", "-pk"):
        running[task.ticket_id] = task
    return {pk: WorkState(pk in with_pull_request, running.get(pk)) for pk in ids}


def state_parts(ticket: Ticket, state: WorkState, *, has_open_pull_request: bool) -> list[str]:
    parts = (
        []
        if has_open_pull_request
        else ["no merge request yet" if not state.has_pull_request else "no open merge request"]
    )
    phase = state.running.phase if state.running is not None else ""
    if state.running is not None:
        parts.append(running_part(state.running))
    steps = remaining_steps(str(ticket.state), phase, has_pr=state.has_pull_request, merge_safe=False)
    parts.append(f"still to come: {', '.join(steps)}")
    return parts


def running_part(task: Task) -> str:
    return f"running: {task.phase} task {task.pk} ({task.status})"


def linked_merge_requests(message: str) -> list[tuple[str, PrRef]]:
    linked: list[tuple[str, PrRef]] = []
    for url in find_pr_urls(message):
        ref = pr_ref_from_url(url)
        if ref is not None and not any(ref.same_pr(known) for _, known in linked):
            linked.append((url, ref))
    return linked


def review_lines(linked: list[tuple[str, PrRef]], *, limit: int) -> list[str]:
    listed = linked[:limit]
    found = reviewer_tickets_by_ref([ref for _, ref in listed])
    states = work_states([review for reviews in found for review in reviews])
    lines: list[str] = []
    for (url, _), reviews in zip(listed, found, strict=True):
        lines.extend(
            [_review(url, review, states[review.pk].running) for review in reviews] or [f"{url} | no review ticket"]
        )
    if more := len(linked) - len(listed):
        lines.append(f"{more} more merge requests not listed")
    return lines


def _review(url: str, review: Ticket, running: Task | None) -> str:
    task = "no review task running" if running is None else running_part(running)
    return f"{url} | review ticket {review.pk} {review.state} | {task}"
