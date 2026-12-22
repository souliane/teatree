"""Which admin acts for a card, a ticket or a merge request: the admin whose answer to a card ordered the work."""

from teatree.core.models.deferred_question import DeferredQuestion, DeferredQuestionAudit
from teatree.core.models.operator_identity import canonical_operator_key
from teatree.core.models.pull_request import PullRequest
from teatree.core.models.ticket import Ticket


def acting_admin_for(subject: DeferredQuestion | Ticket | PullRequest) -> str:
    """``<channel>:<id>`` of that admin, as its answer audit names them; empty when no admin answered."""
    match subject:
        case DeferredQuestion():
            return _answering_admin(subject)
        case PullRequest():
            return subject.ticket.acting_admin
        case Ticket():
            return subject.acting_admin


def resolver_of(audit: DeferredQuestionAudit | None) -> str:
    """Who an audit row names as having settled its card: ``<channel>:<id>`` for an admin, else the rule or agent."""
    return audit.resolver_id if audit is not None else ""


def answering_person(card: DeferredQuestion) -> str:
    """Who answered *card* in person: the registered person its answer names, else the chat account it came from."""
    for audit in card.audits.all():
        if audit.action != "answered":
            continue
        if audit.person:
            return audit.person
        try:
            return canonical_operator_key(audit.resolver_id)
        except ValueError:
            continue
    return ""


def record_acting_admin(card: DeferredQuestion, ticket_id: int | None = None) -> None:
    """The admin who answered *card* acts for its ticket (or *ticket_id*) from now on; a policy answer names nobody."""
    task = card.parked_task or card.task_session
    ticket_id = ticket_id if ticket_id is not None else task.ticket_id if task is not None else None
    if ticket_id is not None and (admin := _answering_admin(card)):
        set_acting_admin(ticket_id, admin)


def set_acting_admin(ticket_id: int, admin: str) -> None:
    Ticket.objects.filter(pk=ticket_id).update(acting_admin=admin)


def _answering_admin(card: DeferredQuestion) -> str:
    if not card.answered_by_an_admin:
        return ""
    audit = card.audits.filter(action="answered").order_by("-pk").first()
    admin = audit.resolver_id.strip() if audit is not None else ""
    return admin if admin.partition(":")[2] else ""
