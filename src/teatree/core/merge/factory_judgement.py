"""What a merge with no person behind it rests on: a review and a critic the factory itself dispatched.

A verdict counts here only when the task that returned it is the one a factory claim armed: the review dispatch
or the self-review claim of this pull request, the merge critic dispatch of its ticket. Those tasks carry a brief
the factory wrote. A verdict recorded by hand, or returned by a task somebody else queued, leaves the merge to a
person, who clears it. A personal instance merges only on a colleague's approval or the owner's order, so a person
stands behind each of its merges already.
"""

from teatree.core.merge.errors import MergePreconditionError
from teatree.core.merge.ticket_resolution import related_gated_tickets, resolve_gated_ticket
from teatree.core.models.auto_review_dispatch import AutoReviewDispatch
from teatree.core.models.critic_dispatch import CriticDispatch
from teatree.core.models.critic_verdict import CriticVerdict
from teatree.core.models.review_verdict import ReviewVerdict
from teatree.core.models.self_pr_review_claim import SelfPrReviewClaim
from teatree.personal_actions import merges_as_the_owner
from teatree.utils.pr_ref import PrRef

_MERGE_TRANSITION = "merge"
_REMEDY = "let the factory's own review and critic run at this head, or have an admin clear the merge"


def _a_person_stands_behind_every_merge() -> bool:
    return merges_as_the_owner()


def dispatched_review_tasks(*, slug: str, pr_id: int) -> set[int]:
    """The review tasks a factory claim armed for the pull request."""
    tasks: set[int] = set()
    for claim in (AutoReviewDispatch, SelfPrReviewClaim):
        tasks.update(
            claim.objects.filter(slug__iexact=slug, pr_id=pr_id, task__isnull=False).values_list("task_id", flat=True)
        )
    return tasks


def dispatched_review_at(*, slug: str, pr_id: int, head_sha: str) -> ReviewVerdict | None:
    """The merge-safe verdict at *head_sha* that a review task the factory armed returned, else ``None``."""
    armed = dispatched_review_tasks(slug=slug, pr_id=pr_id)
    return next(
        (
            verdict
            for verdict in ReviewVerdict.objects.verdicts_at(slug=slug, pr_id=pr_id, head_sha=head_sha)
            if verdict.is_merge_safe() and verdict.task_id in armed
        ),
        None,
    )


def review_stands_behind(*, slug: str, pr_id: int, head_sha: str) -> bool:
    """Whether a merge at *head_sha* that nobody clears has the review it needs beside the recorded verdict."""
    if _a_person_stands_behind_every_merge():
        return True
    return dispatched_review_at(slug=slug, pr_id=pr_id, head_sha=head_sha) is not None


def _undispatched_critic(*, slug: str, pr_id: int, head_sha: str) -> CriticVerdict | None:
    """A merge critic verdict at *head_sha* that no critic dispatch of its ticket returned."""
    if resolve_gated_ticket(slug=slug, pr_id=pr_id) is None:
        return None
    head = head_sha.strip().lower()
    for ticket in related_gated_tickets(slug=slug, pr_id=pr_id):
        verdict = CriticVerdict.objects.latest_for(ticket=ticket, transition=_MERGE_TRANSITION, head_sha=head)
        if verdict is None:
            continue
        armed = CriticDispatch.objects.filter(ticket=ticket, transition=_MERGE_TRANSITION, task__isnull=False)
        if verdict.task_id is None or not armed.filter(task_id=verdict.task_id).exists():
            return verdict
    return None


def assert_factory_judgement(ref: PrRef, head_sha: str) -> None:
    """Refuse a merge no person cleared unless the factory's own review and critic stand behind *head_sha*.

    A head no critic verdict covers yet passes here: the merge-quality gate arms the dispatched critic and
    refuses until it has judged.
    """
    if _a_person_stands_behind_every_merge():
        return
    target = f"{ref.slug}#{ref.pr_id}"
    if not review_stands_behind(slug=ref.slug, pr_id=ref.pr_id, head_sha=head_sha):
        msg = (
            f"{target} is not merged at {head_sha[:8]}: no merge-safe review the factory dispatched covers it; "
            f"{_REMEDY}"
        )
        raise MergePreconditionError(msg)
    if (critic := _undispatched_critic(slug=ref.slug, pr_id=ref.pr_id, head_sha=head_sha)) is not None:
        msg = (
            f"{target} is not merged at {head_sha[:8]}: the merge critic verdict for ticket {critic.ticket_id} "
            f"was not returned by a critic the factory dispatched; {_REMEDY}"
        )
        raise MergePreconditionError(msg)
