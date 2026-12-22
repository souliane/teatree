"""What a restate read: facts that settle its ask deliver it, and unchanged facts start no second restate."""

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from django.db.models import Max

from teatree.agents.agent_verdict_sites import AgentVerdicts
from teatree.agents.result_schema_restating import RESTATED_FACTS_KEY
from teatree.config.loader import clone_root
from teatree.core.models import PullRequest
from teatree.ops.models.owner_ask import OwnerAsk, OwnerAskError
from teatree.ops.models.owner_ask_confirmation import Confirmation
from teatree.ops.models.owner_ask_dispatch import WORKER_STEPS, DispatchOutcome, OwnerAskDispatch
from teatree.ops.models.owner_ask_vocabulary import DISPATCH_BOOKKEEPING, Actor, RefKind
from teatree.owner_asks.delivery import deliver
from teatree.owner_asks.verify import ReadBack, read_each

if TYPE_CHECKING:
    from teatree.ops.models.owner_ask_values import RestateFacts

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Hold:
    held: bool
    unreadable: tuple[str, ...] = ()


def ledger(ask: OwnerAsk) -> list[str]:
    """The ask's own facts: its state, its latest event past the loop's bookkeeping, its messages and its ticket."""
    event = ask.events.exclude(kind__in=DISPATCH_BOOKKEEPING).aggregate(latest=Max("pk"))["latest"]
    message = ask.messages.aggregate(latest=Max("pk"))["latest"]
    lines = [f"state {ask.state}", f"event {event}", f"message {message}"]
    if ask.ticket is None:
        return lines
    reviews = PullRequest.objects.filter(ticket_id=ask.ticket_id).order_by("url").values_list("url", "state")
    return [*lines, f"ticket {ask.ticket_id} {ask.ticket.state}", *(f"pull request {u} {s}" for u, s in reviews)]


def receive() -> list[str]:
    """Keep what each finished restate read on its row, and deliver the asks those facts settle.

    A row whose facts cannot be received is kept as having read nothing, so it is held rather than run again.
    """
    unreadable: list[str] = []
    for row in OwnerAskDispatch.objects.finished_restates():
        try:
            unreadable.extend(_receive(row))
        except Exception as exc:
            logger.exception("ask:%s: what its restate read could not be received", row.ask_id)
            unreadable.append(f"ask:{row.ask_id} what its restate read could not be received: {exc}")
            row.ask.refresh_from_db(fields=["state"])
            row.record_facts(_facts(row.ask, [], delivered=False))
    return unreadable


def _receive(row: OwnerAskDispatch) -> list[str]:
    attempt = row.task.attempts.effective().order_by("-pk").first()
    references, delivered = _claimed(attempt.result if attempt is not None else None)
    readings = read_each(references, workspace=clone_root())
    if readings:
        asker = row.ask.asker
        AgentVerdicts.repeat_work(
            row.ask.title,
            [
                (
                    reading.ref if reading.kind == RefKind.FORGE_MR else "",
                    f"{reading.kind} {reading.ref}: {reading.observed or reading.failure}",
                )
                for reading in readings
            ],
            sender=asker.slack_id if asker is not None else "",
            delivered=delivered,
        )
    if not (delivered and _delivers(row.ask, readings)):
        row.record_facts(_facts(row.ask, readings, delivered=delivered))
    return _unread(row.ask, readings)


def _facts(ask: OwnerAsk, readings: list[ReadBack], *, delivered: bool) -> "RestateFacts":
    return {
        "ledger": ledger(ask),
        "read": [{"kind": reading.kind, "ref": reading.ref, "observed": reading.observed} for reading in readings],
        "delivered": delivered,
    }


def hold(ask: OwnerAsk) -> Hold:
    """Whether *ask*'s last restate changed nothing on facts that still read the same, so no other restate starts.

    A reference that cannot be read now is no change, and one that turns readable is. A held restate that found
    the ask done is delivered here once the delivery check passes, with no second restate.
    """
    row = ask.dispatches.order_by("-pk").first()
    if row is None or row.outcome != DispatchOutcome.UNCHANGED:
        return Hold(held=False)
    facts = cast("RestateFacts", row.facts)
    readings = read_each(facts["read"], workspace=clone_root())
    unreadable = tuple(_unread(ask, readings))
    moved = any(
        not now.failure and now.observed != then["observed"] for now, then in zip(readings, facts["read"], strict=True)
    )
    if moved or ledger(ask) != facts["ledger"]:
        return Hold(held=False, unreadable=unreadable)
    if facts["delivered"]:
        _delivers(ask, readings)
    return Hold(held=True, unreadable=unreadable)


def _claimed(result: object) -> tuple[list[Mapping[str, object]], bool]:
    facts = result.get(RESTATED_FACTS_KEY) if isinstance(result, Mapping) else None
    if not isinstance(facts, Mapping):
        return [], False
    read = facts.get("read")
    references = [item for item in read if isinstance(item, Mapping)] if isinstance(read, list) else []
    return references, facts.get("delivered") is True


def _unread(ask: OwnerAsk, readings: list[ReadBack]) -> list[str]:
    return [f"ask:{ask.pk} {reading.failure}" for reading in readings if reading.failure]


def _delivers(ask: OwnerAsk, readings: list[ReadBack]) -> bool:
    if ask.state not in WORKER_STEPS:
        return False
    confirmation = Confirmation(ask)
    proofs = (
        reading.evidence
        for reading in readings
        if not reading.failure and confirmation.restate_delivers_on(reading.kind, reading.ref)
    )
    try:
        return deliver(ask, proofs, actor=Actor.RESTATE) is not None
    except OwnerAskError:
        logger.exception("ask:%s: the delivery its restate read could not be recorded", ask.pk)
        return False
