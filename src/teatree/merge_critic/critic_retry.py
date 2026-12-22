"""Parks a merge critic that spent its dispatch budget and re-arms it on a bounded schedule."""

from dataclasses import dataclass
from datetime import datetime, timedelta

from django.db import transaction
from django.utils import timezone

from teatree.core.models import CriticDispatch, Task, TaskAttempt, Ticket
from teatree.core.models.critic_verdict import CRITIC_EVIDENCE_UNAVAILABLE_PREFIX
from teatree.core.models.per_head_claim import MAX_DISPATCH_ATTEMPTS
from teatree.merge_gates.merge_gates import MERGE_TRANSITION

PARKED_REARM_DELAY = timedelta(minutes=30)
MAX_PARKED_REARMS = 3
_REARMS_KEY = "critic_parked_rearms"
REFUSAL_PREFIXES = (CRITIC_EVIDENCE_UNAVAILABLE_PREFIX, "critic verdict recording refused:")


@dataclass(frozen=True, slots=True)
class ParkedCritic:
    dispatch_pk: int
    head: str
    attempts: int
    rearms: int
    rearm_at: datetime | None
    refusal: str = ""

    @property
    def spent(self) -> bool:
        return self.rearms >= MAX_PARKED_REARMS

    @property
    def waits_for_owner(self) -> bool:
        return self.spent or bool(self.refusal)

    @property
    def outcome(self) -> str:
        return "critic_refused" if self.refusal else "critic_parked"

    @property
    def detail(self) -> str:
        if self.refusal:
            return (
                f"critic refused: its verdict was refused {self.attempts} times at {self.head[:8]} "
                f"({self.refusal}); the owner is asked"
            )
        died = f"critic parked: it died on {self.attempts} attempts at {self.head[:8]}"
        if self.spent:
            return f"{died}; {self.rearms} re-arms are spent, so it waits for the owner"
        when = "on the next scan" if self.rearm_at is None else f"after {self.rearm_at:%Y-%m-%d %H:%M} UTC"
        return f"{died}; re-armed {when} (re-arm {self.rearms + 1} of {MAX_PARKED_REARMS})"


def _rearms_by_head(ticket: Ticket) -> dict[str, int]:
    recorded = (Ticket.objects.get(pk=ticket.pk).extra or {}).get(_REARMS_KEY)
    return {str(head): int(count) for head, count in recorded.items()} if isinstance(recorded, dict) else {}


def _refusal_of(dispatch: CriticDispatch) -> str:
    error = (
        TaskAttempt.objects.effective()
        .filter(task_id=dispatch.task_id)
        .order_by("-pk")
        .values_list("error", flat=True)
        .first()
    )
    return error if error and error.startswith(REFUSAL_PREFIXES) else ""


def parked_critic(ticket: Ticket, head: str) -> ParkedCritic | None:
    """The merge critic of *head* once it spent its whole dispatch budget and no critic task is left running."""
    dispatch = CriticDispatch.objects.filter(
        ticket=ticket, transition=MERGE_TRANSITION, head_sha=head, attempts__gte=MAX_DISPATCH_ATTEMPTS
    ).first()
    if dispatch is None or dispatch.state == CriticDispatch.State.RESOLVED:
        return None
    if Task.objects.filter(pk=dispatch.task_id, status__in=Task.Status.active()).exists():
        return None
    return ParkedCritic(
        dispatch_pk=dispatch.pk,
        head=head,
        attempts=dispatch.attempts,
        rearms=_rearms_by_head(ticket).get(head, 0),
        rearm_at=None if dispatch.deadline is None else dispatch.deadline + PARKED_REARM_DELAY,
        refusal=_refusal_of(dispatch),
    )


def critic_is_live(ticket: Ticket, head: str) -> bool:
    return CriticDispatch.objects.filter(
        ticket=ticket, transition=MERGE_TRANSITION, head_sha=head, task__status__in=Task.Status.active()
    ).exists()


def release_parked_critic(ticket: Ticket, head: str) -> bool:
    """Give a parked critic ONE more attempt once its delay has passed; the dispatch's own claim arms it."""
    now = timezone.now()
    with transaction.atomic():
        parked = parked_critic(ticket, head)
        if parked is None or parked.waits_for_owner:
            return False
        if parked.rearm_at is not None and now < parked.rearm_at:
            return False
        lowered = CriticDispatch.objects.filter(pk=parked.dispatch_pk, attempts__gte=MAX_DISPATCH_ATTEMPTS).update(
            attempts=MAX_DISPATCH_ATTEMPTS - 1, deadline=now
        )
        if lowered:
            ticket.merge_extra(set_keys={_REARMS_KEY: {**_rearms_by_head(ticket), head: parked.rearms + 1}})
        return bool(lowered)
