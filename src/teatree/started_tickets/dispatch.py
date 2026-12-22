"""Reserve a recovery action without holding a database transaction open while it runs."""

import datetime as dt
import logging
from collections.abc import Callable, Generator
from contextlib import contextmanager
from uuid import uuid4

from django.db import transaction
from django.utils import timezone

from teatree.core.managers_task_claim import redispatch_window
from teatree.core.models import LoopLease, Task, Ticket
from teatree.started_tickets import owed_read
from teatree.started_tickets.intake import fills_a_slot
from teatree.started_tickets.verdict import IDLE_GRACE, Context, Unclassifiable, Verdict, classify_or_skip
from teatree.started_tickets.window import error_action
from teatree.utils.run import granted_git_network_reads

logger = logging.getLogger(__name__)

DISPATCH_LEASE_SECONDS = 300
DISPATCH_NETWORK_READS = 12  # a listing, a fetch and a confirmation for each of about four checkouts


def run(verdict: Verdict, dispatch: Callable[[Verdict], str]) -> str:
    try:
        with _reservation(verdict) as refusal:
            if refusal:
                return f"none: claims are not admitted ({refusal})"
            return _advance(verdict, dispatch)
    except Exception as exc:
        logger.exception("Started-ticket sweep skipped ticket %s", verdict.ticket.pk)
        return error_action(exc)


def _advance(verdict: Verdict, dispatch: Callable[[Verdict], str]) -> str:
    ticket = Ticket.objects.get(pk=verdict.ticket.pk)
    current, _ = _reclassified(ticket)
    if isinstance(current, Unclassifiable):
        return _retry(verdict, ticket, current.reason)
    if current is None or not current.actionable:
        return "none: the ticket no longer needs this recovery action"
    before = current.ticket.extra
    try:
        action = dispatch(current)
    except Exception as exc:
        logger.exception("Recovery of ticket %s failed", ticket.pk)
        return _retry(verdict, ticket, error_action(exc))
    if current.ticket.extra == before and (reason := _owed_reason(current, action)) is not None:
        return _retry(verdict, ticket, reason)
    owed_read.succeeded(ticket, _step(verdict))
    return action


def _step(verdict: Verdict) -> str:
    return f"advance {verdict.phase or verdict.kind.value}"


def _retry(verdict: Verdict, ticket: Ticket, reason: str) -> str:
    if ticket.tasks.filter(status__in=Task.Status.active()).exists():
        return reason
    retry = owed_read.failed(ticket, _step(verdict), reason, until=timezone.now() + IDLE_GRACE, phase=verdict.phase)
    verdict.ticket.extra = ticket.extra
    return retry if ticket.active_wait() else reason


def _owed_reason(verdict: Verdict, action: str) -> str | None:
    ticket = verdict.ticket
    state, extra = ticket.state, ticket.extra
    ticket.refresh_from_db()
    if ticket.state != state or ticket.extra != extra or ticket.active_wait() or fills_a_slot(ticket, verdict):
        return None
    after, now = _reclassified(ticket)
    if isinstance(after, Unclassifiable):
        return after.reason
    if after is not None and after.actionable and not after.on_person and after.unexplained(now):
        return action
    return None


def _reclassified(ticket: Ticket) -> tuple[Verdict | Unclassifiable | None, dt.datetime]:
    """The ticket classified against a fresh read; a read that fails names it like a classifier that fails."""
    with granted_git_network_reads(DISPATCH_NETWORK_READS):
        try:
            ctx = Context.build()
        except Exception as exc:
            logger.exception("The recovery read of ticket %s failed", ticket.pk)
            return Unclassifiable.of(ticket, exc), timezone.now()
        return classify_or_skip(ticket, ctx), ctx.now


@contextmanager
def _reservation(verdict: Verdict) -> Generator[str]:
    name = f"started-ticket-dispatch:{verdict.ticket.pk}"
    owner = uuid4().hex
    acquired = False
    try:
        with redispatch_window() as admission_refusal:
            refusal = admission_refusal or _claim(verdict, name, owner)
            acquired = not refusal
        yield refusal
    finally:
        if acquired:
            with transaction.atomic():
                if LoopLease.objects.release(name, owner=owner):
                    LoopLease.objects.filter(name=name).update(lease_expires_at=timezone.now())


def _claim(verdict: Verdict, name: str, owner: str) -> str:
    ticket = Ticket.objects.select_for_update().get(pk=verdict.ticket.pk)  # select-for-update: caller-atomic
    if ticket.state != verdict.ticket.state or ticket.extra != verdict.ticket.extra:
        return "the ticket changed since it was selected"
    if ticket.tasks.filter(status__in=Task.Status.active()).exists():
        return "the ticket already has an active task"
    # The lease survives the short transaction; a crashed dispatch can be retried after it expires.
    if not LoopLease.objects.acquire(name, owner=owner, lease_seconds=DISPATCH_LEASE_SECONDS):
        return "another tick is dispatching this ticket"
    return ""
