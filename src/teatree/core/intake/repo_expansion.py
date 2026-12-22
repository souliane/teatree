"""Add repositories to a ticket in flight: recorded under the caller's name at once, checked out by a worker job.

It touches no task, claim or delivery lease, so whoever is working on the ticket keeps it; only its repositories change.
"""

import logging
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from functools import partial

from django.db import transaction
from django.tasks import task

from teatree.core.admission.dispatch_mask import job_outstanding
from teatree.core.intake.ticket_checkout import check_out_named_repos
from teatree.core.intake.ticket_repos import record_ticket_repos, repos_without_live_checkout, undeclared_repos
from teatree.core.models import Ticket
from teatree.core.provision.failure_question import CHECKOUT_RETRY, record_provision_failure_question, requeue_provision

logger = logging.getLogger(__name__)

_LEFT_TO_INTAKE = frozenset({Ticket.State.NOT_STARTED, Ticket.State.SCOPED})


class ExpansionRefusedError(Exception):
    """The call is refused whole: the message says why, and nothing was recorded or queued."""


class Provisioning(StrEnum):
    QUEUED = "queued"
    NOT_NEEDED = "not_needed"
    LEFT_TO_INTAKE = "left_to_intake"


@dataclass(frozen=True, slots=True)
class ExpansionOutcome:
    added: tuple[str, ...]
    repos: tuple[str, ...]
    provisioning: Provisioning


def _unfit(ticket: Ticket) -> str:
    if ticket.role == Ticket.Role.REVIEWER or ticket.is_conversation():
        return "a reviewer ticket or a conversation builds nothing, so it has no repositories"
    if ticket.state in Ticket.finished_states():
        return f"the ticket is {ticket.state}: repositories are added only before it merges"
    return ""


def _refusal(ticket: Ticket, names: list[str], *, reason: str, by: str) -> str:
    if not by.strip():
        return "the caller is not named"
    if unfit := _unfit(ticket):
        return unfit
    if not reason.strip():
        return "a reason is required: say why the ticket needs the repository"
    if not names:
        return "no repository is named"
    if unknown := undeclared_repos(ticket, names):
        return f"the overlay does not declare {', '.join(map(repr, unknown))}"
    return ""


def expand_in_flight(ticket: Ticket, repos: Iterable[str], *, reason: str, by: str) -> ExpansionOutcome:
    """Record *repos* on *ticket* as *by* did, then queue the checkout of whatever lacks one."""
    names = [str(name) for name in repos]
    if refusal := _refusal(ticket, names, reason=reason, by=by):
        raise ExpansionRefusedError(refusal)
    added = record_ticket_repos(ticket, names, reason=reason, by=by)
    ticket.refresh_from_db()
    return ExpansionOutcome(tuple(added), tuple(ticket.repos or []), _queue_checkout(ticket))


def _queue_checkout(ticket: Ticket) -> Provisioning:
    if ticket.state in _LEFT_TO_INTAKE:
        return Provisioning.LEFT_TO_INTAKE
    if not repos_without_live_checkout(ticket):
        return Provisioning.NOT_NEEDED
    transaction.on_commit(partial(_enqueue_once, int(ticket.pk)))
    return Provisioning.QUEUED


def _enqueue_once(ticket_id: int) -> None:
    if not job_outstanding(provision_added_repos.module_path, ticket_id):
        provision_added_repos.enqueue(ticket_id)


def _queue_follow_up_for_names_added_since(ticket_id: int, named: frozenset[str]) -> None:
    ticket = Ticket.objects.get(pk=ticket_id)
    if set(ticket.repos or []) - named and repos_without_live_checkout(ticket):
        provision_added_repos.enqueue(ticket_id)


@task()
def provision_added_repos(ticket_id: int, attempt: int = 0) -> None:
    ticket = Ticket.objects.get(pk=ticket_id)
    if ticket.state in Ticket.finished_states() or not repos_without_live_checkout(ticket):
        return
    named = frozenset(ticket.repos or [])
    result = check_out_named_repos(ticket)
    if result.ok:
        _queue_follow_up_for_names_added_since(ticket_id, named)
        return
    logger.warning("Ticket %s: checking out %s failed: %s", ticket_id, ", ".join(ticket.repos), result.detail)
    if not (result.retryable and requeue_provision(provision_added_repos, ticket_id, attempt)):
        record_provision_failure_question(ticket, result.detail, retry=CHECKOUT_RETRY, work_in_flight=True)
