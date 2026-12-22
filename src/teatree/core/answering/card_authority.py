"""Who may answer a question: its recipient or the person who asked for its ticket, and an admin for any.

The one decision every answer surface asks: a chat reply (``loop/question_binding``), a call to the MCP server
(``mcp/access``) and the dashboard inbox (``dash/views/inbox``). A person answers only what a delegated answer may
settle, so an action card stays with an admin; a card raised for the whole factory stays with an admin too, unless its
ticket's overlay names a recipient for it.
"""

from collections.abc import Iterator

from teatree.core.modelkit.phases import is_coordinating
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.operator_identity import OperatorIdentity
from teatree.core.models.question_actions import delegated_refusal
from teatree.core.models.question_subject import subject_ticket
from teatree.core.models.ticket import Ticket
from teatree.core.notify_targets import question_addressee, resolve_user_id
from teatree.types import question_card_kind

NOT_YOURS = "is not yours"


def answer_provenance(channel: str, *, admin: bool) -> str:
    """How an answer given on *channel* is recorded: as the channel's own for an admin, else as a person's."""
    return channel if admin else DeferredQuestion.ResolvedVia.PERSON


def asked_for_by(ticket: Ticket, identity: str) -> bool:
    """Whether *identity*, any sign-in key of one person, is the person who asked for *ticket*."""
    return OperatorIdentity.objects.same_person(identity, ticket.requested_by)


def _is_recipient(question: DeferredQuestion, identity: str, owner_id: str) -> bool:
    """The person the question names, matched as a person; a chat account is one of that person's identities."""
    addressee = question_addressee(question, owner_id=owner_id)
    named = addressee.person or (f"slack:{addressee.user_id}" if addressee.user_id else "")
    return bool(named) and OperatorIdentity.objects.same_person(identity, named)


def _is_requester(question: DeferredQuestion, identity: str) -> bool:
    ticket = subject_ticket(question)
    return question_card_kind(question) is None and ticket is not None and asked_for_by(ticket, identity)


def card_answer_refusal(question: DeferredQuestion, identity: str, *, admin: bool, owner_id: str) -> str:
    """Why *identity* may not answer *question*, empty when it may; *identity* is any sign-in key of the person."""
    if admin:
        return ""
    if not (_is_recipient(question, identity, owner_id) or _is_requester(question, identity)):
        return NOT_YOURS
    return delegated_refusal(question) or ""


def asks_a_person(question: DeferredQuestion) -> bool:
    """An owner card, or what the coordinator asks the person who writes to it: no other run answers that one."""
    asking = question.parked_task
    return question.audience == DeferredQuestion.Audience.ADMIN_QUESTION or (
        asking is not None and is_coordinating(asking.phase)
    )


def answerable_cards(identity: str, *, admin: bool) -> Iterator[DeferredQuestion]:
    """The pending questions *identity* may answer, oldest first; an action card among them takes only a choice."""
    owner_id = resolve_user_id()
    pending = DeferredQuestion.pending().select_related("parked_task__ticket", "task_session__ticket")
    return (
        row
        for row in pending.order_by("created_at", "pk").iterator()
        if not card_answer_refusal(row, identity, admin=admin, owner_id=owner_id)
    )
