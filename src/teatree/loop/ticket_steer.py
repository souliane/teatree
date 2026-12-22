"""Words for the run of a ticket: a live session takes them, a pending task holds them, else the ticket does."""

from dataclasses import dataclass

from django.db.models import Q

from teatree.agents.live_client import (
    LiveClient,
    LiveDeliveryUnknownError,
    LiveOfflineError,
    LiveRefusedError,
    WorkerSessionFacts,
)
from teatree.core.models import SessionCommand, Task, Ticket

STEER_WAIT_SECONDS = 10.0
ATTACHED_TO_CONTEXT = "attached_to_context"
_ANSWERED = SessionCommand.REACHED_THE_RUN | SessionCommand.HANDED_TO_LIVE_SESSION


@dataclass(frozen=True, slots=True)
class Direction:
    """Words for one task of a ticket, under the id that keeps a retry from delivering them twice."""

    ticket_id: int
    task_pk: int
    text: str
    command_id: str


def send_direction(
    client: LiveClient, direction: Direction, *, idle: bool, pause: bool = False, wait: float = STEER_WAIT_SECONDS
) -> SessionCommand | None:
    """The command row once the live session was asked; ``None`` when the command id already holds other words."""
    command, created = SessionCommand.objects.get_or_create(
        command_id=direction.command_id,
        defaults={"ticket_id": direction.ticket_id, "task_id": direction.task_pk, "text": direction.text},
    )
    if command.ticket_id != direction.ticket_id or command.text != direction.text:
        return None
    if command.task_id != direction.task_pk:
        msg = "unsettled session command belongs to a different task"
        raise LiveOfflineError(msg)
    if created or not command.outcome:
        try:
            send = client.pause if pause else client.follow_up if idle else client.steer
            receipt = send(direction.task_pk, direction.text, command_id=direction.command_id, wait=wait)
        except LiveOfflineError:
            if created:
                SessionCommand.objects.filter(pk=command.pk, outcome="", delivery_reserved=False).delete()
            raise
        except LiveDeliveryUnknownError:
            receipt = {"outcome": SessionCommand.UNKNOWN_DELIVERY, "code": None, "accepted_at": None}
        except LiveRefusedError as exc:
            receipt = {"outcome": "rejected", "code": exc.code, "accepted_at": None}
        recorded = command.record_sender_receipt(
            "",
            str(receipt["outcome"]),
            code=str(receipt.get("code") or ""),
            accepted_at=str(receipt.get("accepted_at") or ""),
        )
        if recorded is not None:
            return recorded
        command.outcome = SessionCommand.UNKNOWN_DELIVERY
    return command


def queue_direction(direction: Direction) -> SessionCommand | None:
    """The command row once the words wait for the task's next brief; ``None`` when the id holds other words."""
    command, _created = SessionCommand.objects.get_or_create(
        command_id=direction.command_id,
        defaults={"ticket_id": direction.ticket_id, "task_id": direction.task_pk, "text": direction.text},
    )
    if command.task_id != direction.task_pk or command.text != direction.text:
        return None
    command.outcome = "queued"
    command.save(update_fields=["outcome"])
    return command


def _live_sessions(client: LiveClient, ticket_id: int) -> list[WorkerSessionFacts]:
    try:
        sessions = client.sessions()
    except LiveOfflineError:
        if client.workers():
            raise
        return []
    rows = [row for row in sessions if row["ticket"] == ticket_id]
    return [row for row in rows if row["steerable"] or row["state"] == "idle"]


def steer_ticket_run(ticket: Ticket, text: str, *, command_id: str) -> str:
    """Hand *text* to the ticket's run; the outcome word of the first route that took it.

    A live session that takes the words answers with its receipt; else the oldest pending task holds them as a queued
    command its next brief renders; else the ticket's context keeps them. A worker nobody answers for raises, so the
    caller retries, and the command id keeps the retry from delivering twice.
    """
    receipts = SessionCommand.objects.filter(ticket=ticket, text=text).filter(
        Q(command_id=command_id) | Q(command_id__startswith=f"{command_id}:")
    )
    if outcome := receipts.filter(outcome__in=_ANSWERED).order_by("pk").values_list("outcome", flat=True).first():
        return outcome
    if SessionCommand.unconfirmed_deliveries().filter(pk__in=receipts.values("pk")).exists():
        return SessionCommand.UNKNOWN_DELIVERY
    client = LiveClient()
    for row in _live_sessions(client, ticket.pk):
        direction = Direction(ticket.pk, row["task"], text, f"{command_id}:{row['task']}")
        command = send_direction(client, direction, idle=row["state"] == "idle")
        if command is not None and command.outcome in _ANSWERED | {SessionCommand.UNKNOWN_DELIVERY}:
            return command.outcome
    pending = Task.objects.filter(ticket=ticket, status=Task.Status.PENDING).order_by("pk").first()
    queued = None if pending is None else queue_direction(Direction(ticket.pk, pending.pk, text, command_id))
    if queued is not None:
        return queued.outcome
    if f"[{command_id}]" not in ticket.context:
        ticket.append_context(f"[{command_id}] {text}")
    return ATTACHED_TO_CONTEXT
