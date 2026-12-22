"""The review and critic tasks the factory's own dispatches armed, for a verdict that stands behind a merge."""

from teatree.core.models import Session, Task, Ticket
from teatree.core.models.auto_review_dispatch import AutoReviewDispatch
from teatree.core.models.critic_dispatch import CriticDispatch


def dispatched_review_task(*, slug: str, pr_id: int, sha: str) -> Task:
    """The reviewing task the factory's review dispatch armed for the head, armed here as the sweep does when none is."""
    armed = AutoReviewDispatch.objects.filter(slug=slug, pr_id=pr_id, head_sha=sha.lower(), task__isnull=False).first()
    if armed is not None and armed.task is not None:
        return armed.task
    ticket, _ = Ticket.objects.get_or_create(
        issue_url=f"{slug}#{pr_id}", defaults={"overlay": "t3-teatree", "role": Ticket.Role.REVIEWER}
    )
    session = Session.objects.create(ticket=ticket, agent_id="auto-review-dispatch")
    task = Task.objects.create(
        ticket=ticket, session=session, phase="reviewing", owns_phase_slot=False, status=Task.Status.COMPLETED
    )
    AutoReviewDispatch.objects.update_or_create(
        slug=slug,
        pr_id=pr_id,
        head_sha=sha.lower(),
        defaults={"task": task, "state": AutoReviewDispatch.State.RESOLVED},
    )
    return task


def dispatched_critic_task(ticket: Ticket, head_sha: str) -> Task:
    """The critic task the merge-quality gate's dispatch armed for the head."""
    session = Session.objects.create(ticket=ticket, agent_id="critic-dispatch")
    task = Task.objects.create(
        ticket=ticket, session=session, phase="critic_reviewing", owns_phase_slot=False, status=Task.Status.COMPLETED
    )
    CriticDispatch.objects.update_or_create(
        ticket=ticket, transition="merge", head_sha=head_sha.lower(), defaults={"task": task}
    )
    return task
