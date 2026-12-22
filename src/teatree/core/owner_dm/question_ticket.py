"""Resolve the owning ticket source of a deferred owner question."""

import re
from typing import Literal, TypedDict

from teatree.core.modelkit.card_composition import goes_out_as_written
from teatree.core.modelkit.owner_decision import planning_marker_ticket_pk
from teatree.core.models import DeferredQuestion, Session, Task, Ticket
from teatree.utils.overlay_reader import all_overlays

QuestionSource = Literal["repair", "stuck", "parked", "session"]
STUCK_HALT_PK_RE = re.compile(r"^stuck-redispatch-halt:(\d+)$")
_REPAIR_KEYED = re.compile(r"^repair-(?:stall|cap):(\d+):")


def question_source(question: DeferredQuestion) -> tuple[QuestionSource, int | None] | None:
    """Return the first applicable source and its identifier, if the marker has one."""
    marker = question.dedupe_marker
    if marker.startswith("repair-"):
        match = _REPAIR_KEYED.match(marker)
        return "repair", int(match.group(1)) if match is not None else None
    if match := STUCK_HALT_PK_RE.match(marker):
        return "stuck", int(match.group(1))
    if question.parked_task_id is not None:
        return "parked", question.parked_task_id
    if question.task_session_id is not None:
        return "session", question.task_session_id
    return None


class SentWith(TypedDict):
    about: str
    as_written: bool


def sent_with(question: DeferredQuestion, ticket: Ticket) -> SentWith:
    """What the wording rules read beside the text of *question*: its subject, and whether it goes out as written.

    The subject is the card's own, else the address of *ticket*, else its one repository.
    """
    subject = question.evidence.get("about") if isinstance(question.evidence, dict) else None
    about = str(subject.get("url") or "") if isinstance(subject, dict) else ""
    repository = str(ticket.repos[0]) if len(ticket.repos) == 1 else ""
    return SentWith(about=about or ticket.issue_url or repository, as_written=goes_out_as_written(question.evidence))


def single_question_ticket_id(question: DeferredQuestion) -> int | None:
    """Return a live ticket only when one source can identify it."""
    for overlay in all_overlays().values():
        if overlay.ask_ticket_pk is not None and (asked := overlay.ask_ticket_pk(question)) is not None:
            return asked if Ticket.objects.filter(pk=asked).exists() else None
    source = question_source(question)
    if source is None:
        candidate = planning_marker_ticket_pk(question.dedupe_marker)
        return candidate if candidate is not None and Ticket.objects.filter(pk=candidate).exists() else None
    kind, identifier = source
    if kind in {"repair", "stuck"}:
        candidate = identifier
    elif kind == "parked":
        candidate = Task.objects.filter(pk=identifier).values_list("ticket_id", flat=True).first()
    else:
        candidate = Session.objects.filter(pk=identifier).values_list("ticket_id", flat=True).first()
    return candidate if candidate is not None and Ticket.objects.filter(pk=candidate).exists() else None
