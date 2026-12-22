"""Who did what on one merge request: the requester, the answers, the approvals and the merge, one line each."""

from collections import Counter

from django.db.models import Q

from teatree.core.models import DeferredQuestionAudit, MergeAudit, OnBehalfAudit, Ticket
from teatree.core.models.on_behalf_approval import canonical_on_behalf_target

NOBODY = "no registered person"


def _counted(people: list[str]) -> str:
    ranked = sorted(Counter(people).items(), key=lambda item: (not item[0], item[0]))
    return ", ".join(f"{person or NOBODY} ({count})" for person, count in ranked)


def attribution_lines(
    ticket: Ticket | None, *, slug: str, number: int, forge: str = "gitlab", target_url: str = ""
) -> tuple[str, ...]:
    """The audit lines of the merge request ``slug!number`` and of the ticket that asked for it."""
    scope = target_url or f"{slug}!{number}"
    lines: list[str] = []
    if ticket is not None and ticket.requested_by:
        lines.append(f"Requested by {ticket.requested_by}")
    if ticket is not None:
        questions = Q(question__parked_task__ticket=ticket) | Q(question__task_session__ticket=ticket)
        answers = DeferredQuestionAudit.objects.filter(questions, action="answered").values_list("person", flat=True)
        if answered := _counted(list(answers)):
            lines.append(f"Questions answered by {answered}")
    approvals = OnBehalfAudit.objects.filter(
        target=canonical_on_behalf_target(scope, forge=forge, action="approve"), action__in=("approve", "unapprove")
    ).order_by("executed_at")
    if approved := _counted([audit.person or audit.approver_id for audit in approvals]):
        lines.append(f"Approvals published for {approved}")
    merges = MergeAudit.objects.filter(clear__slug__iexact=slug, clear__pr_id=number).order_by("merged_at")
    if merged := _counted([audit.person for audit in merges]):
        accounts = ", ".join(sorted({audit.forge_account for audit in merges if audit.forge_account}))
        lines.append(f"Merged by {merged}" + (f" as {accounts}" if accounts else ""))
    return tuple(lines)
