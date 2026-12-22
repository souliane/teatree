"""Withdraw a halt card once the phase that halted its ticket has run to success again."""

import datetime as dt
import re
from collections.abc import Sequence
from dataclasses import dataclass

from teatree.core.modelkit.phases import normalize_phase
from teatree.core.models import TaskAttempt, Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.loop.recovered_repair_halts import recovered_lanes
from teatree.started_tickets import asks

_CORE_LANE_MARKER = re.compile(r"^(?:repair-stall|repair-cap):(?P<ticket>\d+):(?P<phase>[a-z0-9_]+)$")


@dataclass(frozen=True, slots=True)
class HaltedLane:
    ticket: Ticket
    phase: str
    since: dt.datetime


def recovered_halts(questions: Sequence[DeferredQuestion]) -> dict[int, str]:
    """The pending halt cards whose halted phase has, since the halt, run to a success no later failure followed."""
    lanes = {question.pk: lane for question in questions if (lane := halted_lane(question)) is not None}
    recovered = recovered_lanes({lane.ticket.pk for lane in lanes.values()})
    started = dict(TaskAttempt.objects.filter(pk__in=recovered.values()).values_list("pk", "started_at"))
    return {
        pk: f"the {lane.phase} phase of its ticket has since run to success"
        for pk, lane in lanes.items()
        if (success := recovered.get((lane.ticket.pk, lane.phase))) is not None and started[success] > lane.since
    }


def halted_lane(question: DeferredQuestion) -> HaltedLane | None:
    """The ticket and phase a halt card is about; ``None`` when it is not a halt card or the lane cannot be proven."""
    if (ask := asks.parse_ask(question)) is not None:
        return _ask_lane(ask) if ask.kind is asks.AskKind.HALT else None
    if (match := _CORE_LANE_MARKER.match(question.dedupe_marker)) is None:
        return None
    ticket = Ticket.objects.filter(pk=int(match["ticket"])).first()
    return None if ticket is None else HaltedLane(ticket, normalize_phase(match["phase"]), question.created_at)


def _ask_lane(ask: asks.Ask) -> HaltedLane | None:
    halted = _attempt_of(ask.ticket_pk, ask.anchor_pk)
    if halted is None or not ask.names_an_attempt:
        return None
    return HaltedLane(halted.task.ticket, normalize_phase(halted.task.phase), halted.started_at)


def _attempt_of(ticket_pk: int, attempt_pk: int) -> TaskAttempt | None:
    return TaskAttempt.objects.select_related("task__ticket").filter(pk=attempt_pk, task__ticket_id=ticket_pk).first()
