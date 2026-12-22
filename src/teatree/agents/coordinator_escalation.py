"""Escalate from a bound task: write the request row, then reach the one coordinator.

One call serves every lane, so the MCP tool, the native toolset and the dynamic tool of a harness cannot
drift apart. The request exists before anything is sent. A live coordinating peer is told over the mailbox;
otherwise the thread's answering task is resumed, and failing that the newest coordinating task of the
standing conversation, with the request as its first input.
"""

import logging
from collections.abc import Callable
from typing import Literal, TypedDict

from asgiref.sync import sync_to_async

from teatree.agents.coordinator_capabilities import mcp_write_granted
from teatree.agents.live_control import PeerIdentity
from teatree.agents.live_mailbox_client import MailboxClient, MailboxError
from teatree.core.answering.escalation import (
    DEADLINE_MINUTES,
    EscalationRefusedError,
    framed_request,
    reach_coordinator,
    record_request,
)
from teatree.core.modelkit.escalation_kinds import ESCALATE
from teatree.core.modelkit.phases import ANSWERING_PHASES, is_coordinating, normalize_phase
from teatree.core.models import Task, Ticket

logger = logging.getLogger(__name__)

_PEER_WAIT_SECONDS = 2


class EscalationReceipt(TypedDict):
    request_id: int
    delivery: Literal["peer", "resumed", "unserved"]
    deadline_minutes: int


def running_task_of(identity: PeerIdentity, *, tool: str) -> Task:
    ticket = identity.get("ticket", "")
    if not ticket.isdecimal():
        msg = f"{tool} is for a task bound to a ticket"
        raise EscalationRefusedError(msg)
    running = list(
        Task.objects.filter(ticket_id=int(ticket), phase=identity.get("phase", ""), status=Task.Status.CLAIMED)
        .select_related("session", "ticket")
        .order_by("pk")[:2]
    )
    if len(running) != 1:
        msg = f"cannot tell which running task is asking; {tool} from the task's own session"
        raise EscalationRefusedError(msg)
    return running[0]


def asking_task(identity: PeerIdentity) -> Task:
    task = running_task_of(identity, tool=ESCALATE)
    if not mcp_write_granted(task, ESCALATE):
        msg = f"the {task.phase} phase does not escalate"
        raise EscalationRefusedError(msg)
    return task


def is_answering_peer(peer: PeerIdentity) -> bool:
    return normalize_phase(peer.get("phase", "")) in ANSWERING_PHASES


def _receivers(peers: list[PeerIdentity], exclude: str) -> list[PeerIdentity]:
    return [peer for peer in peers if peer["address"] != exclude and peer.get("can_receive", True)]


def _live_coordinators(peers: list[PeerIdentity], ticket_id: int, exclude: str) -> list[PeerIdentity]:
    return [p for p in _receivers(peers, exclude) if p.get("ticket") == str(ticket_id) and is_answering_peer(p)]


def _live_coordinator(peers: list[PeerIdentity], ticket_id: int, exclude: str) -> PeerIdentity | None:
    return next(iter(_live_coordinators(peers, ticket_id, exclude)), None)


def _the_live_coordinator(peers: list[PeerIdentity], asker: Task, exclude: str) -> PeerIdentity | None:
    coordinating = [p for p in _receivers(peers, exclude) if is_coordinating(p.get("phase", "")) and p.get("ticket")]
    tickets = {int(p["ticket"]) for p in coordinating if p["ticket"].isdecimal()}
    in_overlay = set(Ticket.objects.filter(pk__in=tickets, overlay=asker.ticket.overlay).values_list("pk", flat=True))
    chosen = next((p for p in coordinating if p["ticket"].isdecimal() and int(p["ticket"]) in in_overlay), None)
    return chosen or _live_coordinator(peers, asker.ticket_id, exclude)


async def _tell(
    client: MailboxClient, pick: Callable[[list[PeerIdentity]], PeerIdentity | None], *, text: str, key: str
) -> bool:
    try:
        peer = await sync_to_async(pick, thread_sensitive=True)(await client.peers())
        if peer is None:
            return False
        receipt = await client.send(peer["address"], text, key, timeout_seconds=_PEER_WAIT_SECONDS)
    except MailboxError:
        logger.warning("Message %s could not reach a live coordinator", key, exc_info=True)
        return False
    return receipt["outcome"].startswith("accepted_")


def answering_task(peers: list[PeerIdentity], ticket_id: int) -> PeerIdentity | None:
    """A live answering task of *ticket_id*; a coordinating one takes an owner's reply as a turn of its thread."""
    return next(
        (
            peer
            for peer in _live_coordinators(peers, ticket_id, exclude="")
            if not is_coordinating(normalize_phase(peer.get("phase", "")))
        ),
        None,
    )


async def tell_answering_task(client: MailboxClient, *, ticket_id: int, text: str, key: str) -> bool:
    """Whether a live answering task of *ticket_id* accepted *text* in time; it answers under its own thread."""
    return await _tell(client, lambda peers: answering_task(peers, ticket_id), text=text, key=key)


async def escalate(client: MailboxClient, *, kind: str, message: str) -> EscalationReceipt:
    asker = await client.self_identity()
    task = await sync_to_async(asking_task, thread_sensitive=True)(asker)
    row = await sync_to_async(record_request, thread_sensitive=True)(task, kind=kind, message=message)
    text = await sync_to_async(framed_request, thread_sensitive=True)(row, task)
    key = f"escalation:{row.pk}"
    told = await _tell(client, lambda peers: _the_live_coordinator(peers, task, asker["address"]), text=text, key=key)
    if told:
        return {"request_id": row.pk, "delivery": "peer", "deadline_minutes": DEADLINE_MINUTES}
    resumed = await sync_to_async(reach_coordinator, thread_sensitive=True)(
        task.ticket.overlay, ticket_id=task.ticket_id, event_id=key, message=text
    )
    return {
        "request_id": row.pk,
        "delivery": "resumed" if resumed else "unserved",
        "deadline_minutes": DEADLINE_MINUTES,
    }
