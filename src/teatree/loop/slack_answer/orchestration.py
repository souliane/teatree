"""Dedupe first, then dispatch — the inbound loop's orchestration half.

Reading a message as "something must be done" is only half a decision. The other
half is whether anyone is already doing it. Minting a second lane for work a
live lane already owns is not a wasted token budget, it is two agents writing
the same files: in a shared checkout the loser's work is reverted by the
winner's own pre-commit stash, and the owner is told twice that their request was
picked up.

So every dispatch goes through :func:`find_coverage` first, and it resolves
against the control plane's own records — Tasks, their Tickets, their Sessions —
never against the text of the message. Three questions, cheapest first:

1. **Is this exact message already dispatched?** The ticket a dispatch mints
    records its ``slack_ts`` (and every coalesced follow-up ts), so a re-run of
    the cycle recognises its own lane instead of minting a rival. This is what
    makes the whole path safe to retry after a failed thread post.
2. **Is the same REQUEST already in flight?** Keyed on the interpreted
    ``work_summary``, not the raw words, so "the date rounding is still wrong"
    and "did anyone look at the date rounding yet" collapse onto one lane.
3. **Is the subject already a live ticket?** A forge URL in the message that the
    factory already tracks in a non-terminal state is covered by that ticket,
    whatever words the owner used around it.

Coverage found is REPORTED, never silently swallowed: the caller posts it in the
thread. Telling the owner "task 42 has this" is the information they actually
need — it is what stops them waiting, or asking again.
"""

import logging
import uuid
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from django.db import transaction

from teatree.agents.data_fence import data_rule, fenced
from teatree.agents.session_lineage import attempts_that_ran
from teatree.core.managers_issue_match import reference_issue_q
from teatree.core.modelkit.phase_words import phase_words
from teatree.core.modelkit.phases import COORDINATING_PHASE
from teatree.core.models import Session, SessionCommand, Task, ThreadBinding, Ticket
from teatree.core.models.asker import asker_stamp
from teatree.core.models.newest_task import newest_of
from teatree.core.models.question_text import question_fingerprint
from teatree.core.models.thread_binding import slack_command_id
from teatree.core.models.ticket_start_record import is_live_message, refuse_unapproved_start
from teatree.core.models.types import SlackAnswerContext
from teatree.core.owner_dm.dashboard_channel import sender_identity
from teatree.loop.inbound_reading import InboundReading
from teatree.types import AskerLevel
from teatree.url_classify import find_forge_refs
from teatree.utils.standing_conversation import factory_row_anchor, is_factory_row_anchor, standing_conversation_anchor

if TYPE_CHECKING:
    from teatree.core.models import PendingChatInjection
    from teatree.loop.slack_answer.coalescing import _Unit

logger = logging.getLogger(__name__)

#: The phase a DM-originated lane runs in. It routes to the bounded answerer
#: sub-agent, which is the factory's front door for anything the owner says
#: — it answers, or it files and dispatches onward.
DISPATCH_PHASE = "answering"

#: How many active tasks a coverage scan reads. Active tasks are the machine's
#: live lanes; there are tens at most, and an unbounded scan on the reactive
#: path is a latency risk nobody is watching for.
_ACTIVE_SCAN_LIMIT = 200

_SLACK_ANSWER_KEY = "slack_answer"
_RESTART_TS_PREFIX = "coordinator-keeper-"

#: ``Ticket.short_description``'s own column width — the lane's card label is
#: truncated to it rather than to a second hand-maintained number.
_DESCRIPTION_LIMIT = 80


class CoverageKind(StrEnum):
    """Why an inbound request needs no new lane."""

    #: A lane already exists for THIS message — a re-run of the same cycle.
    THIS_MESSAGE = "this_message"
    #: A live lane is working the same interpreted request.
    SAME_REQUEST = "same_request"
    #: The forge subject named in the message is a live ticket already.
    SAME_SUBJECT = "same_subject"


@dataclass(frozen=True, slots=True)
class Coverage:
    """The existing lane that makes a new dispatch unnecessary."""

    kind: CoverageKind
    reference: str
    subject: str = ""

    @property
    def is_this_messages_own_lane(self) -> bool:
        """Whether this coverage IS the lane minted for the message being processed.

        The caller reports it as a fresh dispatch rather than as a rival, because
        it is: the previous attempt created the lane and failed to post about it.
        """
        return self.kind is CoverageKind.THIS_MESSAGE

    def describe(self) -> str:
        subject = f" — {self.subject}" if self.subject else ""
        return f"{self.reference}{subject}"


def work_fingerprint(reading: InboundReading, text: str) -> str:
    """The dedupe key for a request: its interpreted summary, else its raw text.

    Keying on the model's normalised ``work_summary`` is what makes the dedupe
    resolve two differently-worded reports of one problem onto one lane. The raw
    text is the fallback for a heuristic reading, which has no summary to offer;
    it dedupes only verbatim repeats, which is still better than nothing.
    """
    return question_fingerprint(reading.work_summary or text)


def find_coverage(
    *,
    fingerprint: str,
    slack_ts: str,
    coalesced_ts: tuple[str, ...],
    overlay: str,
    text: str,
) -> Coverage | None:
    """The live lane that already covers this request, or ``None``.

    Reads only committed control-plane state, so it is safe to call from any
    cycle at any time; it creates nothing and stamps nothing.
    """
    own_ts = {slack_ts, *coalesced_ts} - {""}
    for task in _active_tasks(overlay):
        origin = _slack_origin(task)
        if own_ts & _recorded_ts(origin):
            return Coverage(
                kind=CoverageKind.THIS_MESSAGE,
                reference=_task_reference(task),
                subject=_origin_subject(origin),
            )
        if fingerprint and origin.get("fingerprint") == fingerprint:
            return Coverage(
                kind=CoverageKind.SAME_REQUEST,
                reference=_task_reference(task),
                subject=_origin_subject(origin),
            )
    return _subject_coverage(text=text, overlay=overlay)


@dataclass(frozen=True, slots=True)
class WorkOrigin:
    """Where a dispatched lane came from — the Slack message that caused it.

    Grouped because these five always travel together and mean nothing apart: they
    are one message's identity, not five independent knobs.
    """

    overlay: str
    channel: str
    slack_ts: str
    coalesced_ts: tuple[str, ...]
    text: str
    thread_root: str = ""
    sender_id: str = ""
    level: AskerLevel = AskerLevel.UNKNOWN

    @property
    def is_live_admin_message(self) -> bool:
        return self.level is AskerLevel.ADMIN and is_live_message(self.slack_ts)

    @property
    def is_coordinator_restart(self) -> bool:
        """The keeper's start of the factory's coordinator (:meth:`coordinator_restart`): no Slack message behind it."""
        return is_keeper_start(level=self.level, channel=self.channel, slack_ts=self.slack_ts)

    @classmethod
    def coordinator_restart(cls, overlay: str, *, text: str) -> "WorkOrigin":
        slack_ts = f"{_RESTART_TS_PREFIX}{uuid.uuid4().hex}"
        return cls(overlay=overlay, channel="", slack_ts=slack_ts, coalesced_ts=(), text=text, level=AskerLevel.ADMIN)

    @property
    def answer_root(self) -> str:
        """The thread every answer to this message is posted in: the thread it was written in, else its own."""
        return self.thread_root or self.slack_ts

    @classmethod
    def of_unit(cls, unit: "_Unit", *, level: AskerLevel = AskerLevel.UNKNOWN) -> "WorkOrigin":
        return cls(
            overlay=unit.overlay,
            channel=unit.channel,
            slack_ts=unit.slack_ts,
            coalesced_ts=tuple(row.slack_ts for row in unit.rows),
            text=unit.text,
            thread_root=unit.lead.thread_ts,
            sender_id=unit.lead.user_id,
            level=level,
        )

    @classmethod
    def of_lost_turn(cls, command: SessionCommand, message: "PendingChatInjection | None") -> "WorkOrigin | None":
        """The turn a lost command carried: its stored message's, else its own text and the thread it answers in."""
        if message is not None:
            return cls(
                overlay=message.overlay,
                channel=message.channel,
                slack_ts=message.slack_ts,
                coalesced_ts=(message.slack_ts,),
                text=command.text,
                thread_root=message.thread_ts,
                sender_id=message.user_id,
                level=AskerLevel.ADMIN,
            )
        if not command.answer_channel:
            return None
        return cls(
            overlay=command.ticket.overlay,
            channel=command.answer_channel,
            slack_ts=command.answer_thread_ts,
            coalesced_ts=(),
            text=command.text,
            level=AskerLevel.ADMIN,
        )


def is_keeper_start(*, level: object, channel: object, slack_ts: object) -> bool:
    """Whether an origin, or the one a task recorded, is the keeper's start: admin level, no channel, a minted ts."""
    return level == AskerLevel.ADMIN and not channel and str(slack_ts or "").startswith(_RESTART_TS_PREFIX)


def started_by_the_keeper(task: Task) -> bool:
    origin = task.slack_answer_context()
    return is_keeper_start(
        level=origin.get("asker_level"), channel=origin.get("channel"), slack_ts=origin.get("slack_ts")
    )


def _standing_anchor(*, origin: WorkOrigin, phase: str) -> str:
    """The admins' coordinating conversations share the factory row; every other one is its sender's own row."""
    if phase == COORDINATING_PHASE and origin.level is AskerLevel.ADMIN:
        return factory_row_anchor(overlay=origin.overlay, phase=phase)
    return standing_conversation_anchor(overlay=origin.overlay, phase=phase, requester=origin.sender_id)


def standing_conversation(*, origin: WorkOrigin, phase: str) -> Ticket:
    ticket, _created = Ticket.objects.get_or_create(
        issue_url=_standing_anchor(origin=origin, phase=phase),
        defaults={
            "overlay": origin.overlay,
            "role": Ticket.Role.AUTHOR,
            "short_description": f"Messages to TeaTree ({phase_words(phase).lower()})"[:_DESCRIPTION_LIMIT],
        },
    )
    return ticket


def open_conversation(*, origin: WorkOrigin, phase: str) -> Ticket:
    """Bind *origin*'s thread to the ONE standing conversation row of *phase*; no message ever mints a ticket.

    The row is only the host every Slack conversation's tasks hang off. What a message asked, and where its
    answer goes, is recorded on its task (``Task.slack_origin``) and on this thread's binding, never on the
    row, so two threads sharing it can never answer into each other.
    """
    ticket = standing_conversation(origin=origin, phase=phase)
    if origin.channel:
        ThreadBinding.bind(ticket=ticket, channel=origin.channel, thread_ts=origin.answer_root)
    return ticket


def _hosting_ticket(binding: ThreadBinding | None, *, origin: WorkOrigin, phase: str) -> Ticket:
    """A bound thread keeps its ticket, but a work ticket never hosts a coordinator: its run would hold the checkout."""
    if binding is None:
        return open_conversation(origin=origin, phase=phase)
    if is_factory_row_anchor(binding.ticket.issue_url) and origin.level is not AskerLevel.ADMIN:
        return standing_conversation(origin=origin, phase=phase)
    hosts_coordinators = Task.objects.filter(ticket_id=binding.ticket_id, phase=phase).exists()
    if phase == COORDINATING_PHASE and (origin.level is AskerLevel.ADMIN or not hosts_coordinators):
        standing = standing_conversation(origin=origin, phase=phase)
        if binding.ticket_id != standing.pk:
            return standing
    return binding.ticket


def bind_first_contact(unit: "_Unit", reading: InboundReading, binding: ThreadBinding | None) -> None:
    """Bind an answered-in-place message's thread, so the next reply routes by its binding."""
    del reading
    if binding is None:
        open_conversation(origin=WorkOrigin.of_unit(unit), phase=DISPATCH_PHASE)


def message_origin(*, reading: InboundReading, fingerprint: str, origin: WorkOrigin) -> SlackAnswerContext:
    """What one Slack message asked and where its answer goes — the task's own record of its thread."""
    root = origin.answer_root
    return {
        "channel": origin.channel,
        "slack_ts": root,
        "coalesced_ts": sorted({*origin.coalesced_ts, origin.slack_ts} - {""}),
        "question": origin.text,
        "fingerprint": fingerprint,
        "intent": str(reading.intent),
        "implies_work": True,
        "work_summary": reading.work_summary,
        **asker_stamp(origin.level, origin.sender_id),
    }


def dispatch_work(
    *,
    reading: InboundReading,
    fingerprint: str,
    origin: WorkOrigin,
    phase: str = DISPATCH_PHASE,
) -> Task:
    """Start ONE task for *origin*'s message through the ordinary Session/Task path, and no new ticket.

    Nothing here is fire-and-forget: the Task is PENDING and claimable by the
    loop's own ``claim-next``, the Session gives it an identity, and the task
    carries the message's origin so a later cycle (or a human) can trace it back
    to the message that caused it — and so :func:`find_coverage` recognises it.

    A thread already bound keeps its ticket (a work ticket, or an older conversation
    row), except that a coordinating task hangs off the standing row and leaves the
    thread bound to its work ticket. An unbound one joins the standing conversation row of *phase*
    (:func:`open_conversation`): that row is never admissible, so nothing intake
    finds is promised by it. The work item is the real forge issue the answering
    phase files through :func:`~teatree.core.answering.work_item_filing.file_work_item`;
    only that row is findable by intake, and only it may be announced to the owner.
    The message's session command makes a retry return the task it already started.
    """
    overlay, channel, slack_ts, text = origin.overlay, origin.channel, origin.slack_ts, origin.text
    root = origin.answer_root
    command_id = slack_command_id(overlay, channel, slack_ts)
    record = message_origin(reading=reading, fingerprint=fingerprint, origin=origin)
    with transaction.atomic():
        binding = (
            ThreadBinding.objects.select_related("ticket")
            .filter(overlay=overlay, channel=channel, thread_ts=root)
            .first()
        )
        ticket = _hosting_ticket(binding, origin=origin, phase=phase)
        restart = phase == COORDINATING_PHASE and origin.is_coordinator_restart
        refuse_unapproved_start(ticket, phase=phase, admin_message=origin.is_live_admin_message or restart)
        if binding is not None and (existing := SessionCommand.objects.filter(command_id=command_id).first()):
            if existing.ticket_id != ticket.pk or existing.text != text:
                msg = "A Slack message already belongs to another session command"
                raise ValueError(msg)
            return existing.task
        if not ticket.is_standing_conversation():
            _stamp_ticket_origin(ticket, record, coalesced_ts=origin.coalesced_ts, slack_ts=slack_ts)
        if origin.sender_id and not is_factory_row_anchor(ticket.issue_url):
            ticket.record_requester(sender_identity(channel, origin.sender_id))
        session = Session.objects.create(ticket=ticket, overlay=overlay, agent_id=phase)
        earlier = _conversation_to_resume(ticket, phase, origin=origin)
        task = Task.objects.create(
            ticket=ticket,
            session=session,
            subject=(reading.work_summary or text)[:120],
            phase=phase,
            execution_reason=_execution_reason(reading, slack_ts=slack_ts, text=text),
            parent_task=earlier,
            session_continuation=Task.SessionContinuation.PARENT if earlier else Task.SessionContinuation.FRESH,
            slack_origin=record,
            owns_phase_slot=False,
        )
        SessionCommand.objects.create(
            command_id=command_id, ticket=ticket, task=task, text=text, outcome="queued_followup"
        )
        return task


def _stamp_ticket_origin(
    ticket: Ticket, record: SlackAnswerContext, *, coalesced_ts: tuple[str, ...], slack_ts: str
) -> None:
    """Keep a ticket of its own's ``slack_answer`` current, as its older readers expect; the standing row has none."""
    extra = dict(ticket.extra or {})
    prior = dict(extra.get(_SLACK_ANSWER_KEY) or {})
    prior.update(record)
    prior["coalesced_ts"] = sorted({*prior.get("coalesced_ts", []), *coalesced_ts, slack_ts} - {""})
    extra[_SLACK_ANSWER_KEY] = prior
    ticket.extra = extra
    ticket.save(update_fields=["extra"])


def _conversation_to_resume(ticket: Ticket, phase: str, *, origin: WorkOrigin) -> Task | None:
    """The coordinator task whose conversation the next one continues; other phases start fresh.

    On a ticket of its own that is its last coordinator task, and on the factory's coordinator row its latest one,
    running or not: the admins' single seat runs them one after the other. On a colleague's standing row it is their
    latest coordinator task in this channel, none while it still runs. The conversation ends at the resume cap only,
    never at a stop, and only a task of the origin's asker level is continued.
    """
    if phase != COORDINATING_PHASE:
        return None
    asker_level = str(origin.level)
    if not ticket.is_standing_conversation() or is_factory_row_anchor(ticket.issue_url):
        latest = newest_of(
            Task.objects.filter(ticket=ticket, phase=COORDINATING_PHASE, slack_origin__asker_level=asker_level)
        )
    else:
        latest = newest_of(
            ThreadBinding.conversation_coordinators(overlay=origin.overlay, channel=origin.channel).filter(
                ticket=ticket, slack_origin__asker_level=asker_level
            )
        )
        if latest is not None and latest.status in Task.Status.active():
            return None
    if latest is None or _past_resume_cap(latest):
        return None
    return latest


def _past_resume_cap(task: Task) -> bool:
    last = attempts_that_ran(task).first()
    return last is not None and last.cannot_continue_its_conversation()


def _execution_reason(reading: InboundReading, *, slack_ts: str, text: str) -> str:
    summary = f"\nInterpreted as: {reading.work_summary}" if reading.work_summary else ""
    return (
        f"[{reading.intent}] Owner Slack message at ts={slack_ts}:\n"
        f"{fenced('OWNER MESSAGE', text)}\n{data_rule('OWNER MESSAGE')}{summary}"
    )


def _active_tasks(overlay: str) -> list[Task]:
    return list(
        Task.objects.filter(status__in=Task.Status.active(), ticket__overlay=overlay)
        .select_related("ticket")
        .order_by("-pk")[:_ACTIVE_SCAN_LIMIT]
    )


def _slack_origin(task: Task) -> dict:
    return dict(task.slack_answer_context())


def _recorded_ts(origin: dict) -> set[str]:
    coalesced = origin.get("coalesced_ts")
    recorded = set(coalesced) if isinstance(coalesced, list) else set()
    lead = origin.get("slack_ts")
    if isinstance(lead, str) and lead:
        recorded.add(lead)
    return {ts for ts in recorded if isinstance(ts, str) and ts}


def _origin_subject(origin: dict) -> str:
    summary = origin.get("work_summary") or origin.get("question") or ""
    return str(summary)[:120]


def _task_reference(task: Task) -> str:
    return f"task {task.pk} ({task.phase or 'unphased'})"


def _subject_coverage(*, text: str, overlay: str) -> Coverage | None:
    """A live ticket for a forge URL named in *text*.

    A ticket the factory is already carrying through its lifecycle covers every
    request about that subject, even one with no task claimed at this instant —
    a ticket between phases is still someone's work, and dispatching alongside it
    is exactly the rival lane this function exists to prevent.
    """
    urls = find_forge_refs(text)
    if not urls:
        return None
    for url in urls:
        ticket = (
            Ticket.objects.filter(reference_issue_q(url), overlay=overlay)
            .exclude(state__in=Ticket.settled_states())
            .order_by("-pk")
            .first()
        )
        if ticket is not None:
            return Coverage(
                kind=CoverageKind.SAME_SUBJECT,
                reference=f"ticket {ticket.pk} ({ticket.state})",
                subject=url,
            )
    return None


__all__ = [
    "DISPATCH_PHASE",
    "Coverage",
    "CoverageKind",
    "WorkOrigin",
    "bind_first_contact",
    "dispatch_work",
    "find_coverage",
    "message_origin",
    "open_conversation",
    "work_fingerprint",
]
