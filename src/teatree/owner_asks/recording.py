from uuid import UUID, uuid4

from teatree.core.models import Ticket
from teatree.ops.models import Operator
from teatree.ops.models.operator import OperatorRoleError
from teatree.ops.models.owner_ask import OwnerAsk, OwnerAskError, bounded_summary
from teatree.ops.models.owner_ask_message import Disposition, OwnerAskMessage
from teatree.ops.models.owner_ask_vocabulary import AskSource
from teatree.owner_asks.filing import FileReceipt, file_request, message_for_filing
from teatree.owner_asks.owner_ask_pointer import Fingerprint, exact_digest, fingerprint_of


def file_new_ask(words: str, *, summary: str, ticket: int | None = None, asker: str = "") -> OwnerAsk:
    linked = Ticket.objects.filter(pk=ticket).first() if ticket is not None else None
    if ticket is not None and linked is None:
        msg = f"no ticket {ticket}"
        raise OwnerAskError(msg)
    if not words.strip():
        msg = "refused: a blank request is no ask"
        raise OwnerAskError(msg)
    try:
        owner = Operator.objects.named_admin(asker)
    except OperatorRoleError as exc:
        raise OwnerAskError(str(exc)) from exc
    message = OwnerAskMessage.objects.capture(
        fingerprint=fingerprint_of(words), source=AskSource.CLI, durable_key=f"cli:{uuid4().hex}", asker=owner
    )
    return message.file(summary=summary, ticket=linked)


def file_selected(requester: Operator, summary: str, *, message_id: int | None, request_id: str | None) -> FileReceipt:
    """Only the paraphrase travels with a request ID; the same ID and summary replay the receipt."""
    if (message_id is None) == (request_id is None):
        msg = "name exactly one of request_id (a new UUID kept for this item) and message_id"
        raise OwnerAskError(msg)
    if message_id is not None:
        message = message_for_filing(message_id, requester)
    else:
        try:
            key = f"selection:{requester.pk}:{UUID(str(request_id))}"
        except ValueError as exc:
            msg = f"request_id {request_id!r} is not a UUID"
            raise OwnerAskError(msg) from exc
        message = OwnerAskMessage.objects.capture(
            fingerprint=Fingerprint(exact_digest(key), ()), source=AskSource.CLI, durable_key=key, asker=requester
        )
    if message.disposition == Disposition.FILED and message.summary == bounded_summary(summary):
        return {"ask_id": message.ask_id, "question_id": None}
    return file_request(message, summary)
