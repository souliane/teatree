"""An idle factory holding tasks back for more than fifteen minutes names each held ticket and why it waits."""

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from django.db.models import OuterRef, Q, Subquery
from django.db.models.functions import Coalesce
from django.utils import timezone

from teatree.core._checking_gather import ticket_urls
from teatree.core.agent_admission import headless_capacity
from teatree.core.factory.stuck_ticket_halt import ticket_halt_is_current
from teatree.core.managers_admission import seated_pending_rows
from teatree.core.managers_task_claim import claim_admission_block_reason
from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.modelkit.task_failure_taxonomy import SUPERSEDED_PREFIX
from teatree.core.modelkit.ticket_card_title import neutral_link_label, safe_ticket_card_title
from teatree.core.models import LIMIT_PARKED_PREFIX, OPERATOR_PAUSED_PREFIX, Task, TaskAttempt, Ticket
from teatree.core.models.usage_window_state import (
    ADMISSION_HELD_PREFIX,
    CHECKOUT_PARKED_PREFIX,
    CHECKPOINT_PARKED_PREFIX,
    OWN_LOGINS_PARK_MARK,
    PARK_ERROR_PREFIXES,
    REVIEW_HELD_PREFIX,
    WINDOW_HELD_PREFIX,
)
from teatree.core.notify import NotifyKind, notify_user
from teatree.core.owner_dm.admin_post_contract import AdminMessage, problems
from teatree.incidents.idle_with_pending_signal import IDLE_WITH_PENDING_SIGNAL
from teatree.incidents.stale_exhaustion_window import subscription_account_reads_healthy
from teatree.loop.scanners.base import ScanSignal
from teatree.seam_default.credentials import FACTORY_OVERLAY

PENDING_FOR = timedelta(minutes=15)
IDLE_BELOW = 0.5
NO_REFUSAL = "no worker has claimed it yet: an admission limit or the queue holds it"
LAST_RUN_FAILED = "its last run failed and it waits to run again"
#: Why a task waits, in words an admin reads; the recorded reason itself is a code for operators.
WAIT_WORDS: tuple[tuple[str, str], ...] = (
    (LIMIT_PARKED_PREFIX, "waits for a model usage window"),
    (CHECKPOINT_PARKED_PREFIX, "waits to resume after a restart"),
    (CHECKOUT_PARKED_PREFIX, "waits for its checkout, which is held or cannot be checked"),
    (REVIEW_HELD_PREFIX, "its review waits until its checkout and its merge request show the same commit"),
    (ADMISSION_HELD_PREFIX, "the factory has not admitted it to run"),
    (SUPERSEDED_PREFIX, "a newer task replaces it"),
)


def write_seats() -> int:
    capacity = headless_capacity()
    # A holding count admits no new work, so a short queue then says nothing about idleness.
    return 0 if capacity.hold else capacity.count


def wait_words(error: str) -> str:
    if not error:
        return NO_REFUSAL
    return next((words for prefix, words in WAIT_WORDS if error.startswith(prefix)), LAST_RUN_FAILED)


@dataclass(frozen=True)
class _Waiting:
    pk: int
    ticket_id: int
    error: str


def _named(ticket: Ticket, url: str) -> str:
    """The ticket as a link to its issue, else its newest merge request, under a title an admin's message may carry."""
    neutral = neutral_link_label(url)
    named = f"<{url}|{safe_ticket_card_title(ticket.card_description, ticket.extra, neutral, url=url)}>"
    return f"<{url}|{neutral}>" if problems(AdminMessage(channel="", text=named)) else named


def _ticket_line(named: str, waiting: list[_Waiting]) -> str:
    reasons = Counter(wait_words(entry.error) for entry in waiting)
    why = "; ".join(f"{reason} ({count} tasks)" if count > 1 else reason for reason, count in reasons.most_common())
    return f"- {named}: {why}."


def _post_text(waiting: list[_Waiting]) -> str:
    by_ticket: defaultdict[int, list[_Waiting]] = defaultdict(list)
    for entry in waiting:
        by_ticket[entry.ticket_id].append(entry)
    tickets = Ticket.objects.in_bulk(list(by_ticket))
    links = ticket_urls(tickets.values())
    lines = []
    unlinked = []
    for pk, entries in sorted(by_ticket.items()):
        if url := links.get(pk):
            lines.append(_ticket_line(_named(tickets[pk], url), entries))
        else:
            unlinked.extend(entries)
    if unlinked:
        count = len(unlinked)
        label = "task" if count == 1 else "tasks"
        lines.append(_ticket_line(f"{count} {label} with no issue or merge request link", unlinked))
    head = f"{len(waiting)} tasks have waited over 15 minutes while the worker is mostly idle. Why they wait:"
    return "\n".join([head, *lines])


@dataclass
class IdleWithPendingScanner:
    name: str = field(default="factory_idle_with_pending", init=False)

    def scan(self) -> list[ScanSignal]:
        now = timezone.now()
        waiting = self._waiting(now)
        if not waiting or self._occupied(now) >= IDLE_BELOW * write_seats():
            return []
        oldest = min(entry.pk for entry in waiting)
        text = _post_text(waiting)
        notify_user(
            text,
            kind=NotifyKind.INFO,
            idempotency_key=f"{IDLE_WITH_PENDING_SIGNAL}:{oldest}:{now:%Y-%m-%dT%H}",
            audience=NotifyAudience.ADMIN_ESCALATION,
            factory_wide=True,
        )
        return [ScanSignal(kind="factory.idle_with_pending", summary=text, payload={"tasks": [e.pk for e in waiting]})]

    @staticmethod
    def _occupied(now: datetime) -> int:
        claimed = Task.objects.filter(status=Task.Status.CLAIMED, lease_expires_at__gt=now).count()
        return claimed + seated_pending_rows(Task.objects.all(), now).count()

    @staticmethod
    def _waiting(now: datetime) -> list[_Waiting]:
        if claim_admission_block_reason():
            return []
        attempts = TaskAttempt.objects.effective().filter(task_id=OuterRef("pk")).order_by("-pk")
        not_a_park = Q()
        for prefix in PARK_ERROR_PREFIXES:
            not_a_park &= ~Q(error__startswith=prefix)
        held = Q(pk__in=Task.objects.claimable().filter(status=Task.Status.PENDING).values("pk")) | Q(
            status=Task.Status.PENDING, not_before__gt=now
        )
        rows = (
            Task.objects.filter(held)
            .annotate(
                newest_error=Subquery(attempts.values("error")[:1]),
                waiting_since=Coalesce(Subquery(attempts.filter(not_a_park).values("ended_at")[:1]), "created_at"),
            )
            .filter(waiting_since__lte=now - PENDING_FOR)
            .values_list("pk", "ticket_id", "newest_error", "not_before")
        )
        waiting = [
            _Waiting(pk, ticket_id, error or "")
            for pk, ticket_id, error, not_before in rows
            if not (error or "").startswith((OPERATOR_PAUSED_PREFIX, WINDOW_HELD_PREFIX))
            and OWN_LOGINS_PARK_MARK not in (error or "")
            and (not_before is None or not_before <= now or (error or "").startswith(PARK_ERROR_PREFIXES))
        ]
        halted = Ticket.objects.filter(pk__in={entry.ticket_id for entry in waiting}, extra__stuck_halt__isnull=False)
        halted_pks = {ticket.pk for ticket in halted if ticket_halt_is_current(ticket)}
        waiting = [entry for entry in waiting if entry.ticket_id not in halted_pks]
        if any(entry.error.startswith(LIMIT_PARKED_PREFIX) for entry in waiting) and not (
            subscription_account_reads_healthy(FACTORY_OVERLAY)
        ):
            waiting = [entry for entry in waiting if not entry.error.startswith(LIMIT_PARKED_PREFIX)]
        return waiting
