"""The thread so far and the owner's open work, read by code before every coordinating turn.

A line in the brief cannot make a model look, so code puts both in front of every turn
and the brief tells the model to resolve what the owner refers to from them. A read that fails is stated, never shown
as an empty list.
"""

import re
from collections.abc import Callable

from django.core.exceptions import ImproperlyConfigured
from django.db import DatabaseError
from django.db.models import Q

from teatree.agents.colleague_run import answers_an_admin
from teatree.agents.coordinator_audience import audience_lines, is_direct_message_channel
from teatree.agents.coordinator_handoff import HandoffInput
from teatree.agents.coordinator_recent_work import REFERENT_RULE_LINES, listed_ticket_title, recent_pull_request_lines
from teatree.agents.coordinator_slack_thread import slack_thread_lines, thread_lines
from teatree.agents.coordinator_turn_rules import TURN_RULE_LINES
from teatree.agents.coordinator_work_lookup import (
    WorkState,
    linked_merge_requests,
    review_lines,
    state_parts,
    work_states,
)
from teatree.agents.data_fence import clean_line, data_rule, fenced, unfenced
from teatree.agents.live_instance import instance_name
from teatree.agents.result_payloads import answer_text
from teatree.agents.standing_rules import standing_rule_lines
from teatree.agents.withheld_answer import withheld_feedback_lines
from teatree.core import overlay_loader
from teatree.core.modelkit.gate_verdict import guarded_read
from teatree.core.modelkit.phases import COORDINATING_PHASE
from teatree.core.models import PullRequest, Task, ThreadBinding, Ticket
from teatree.core.models.operator_identity import canonical_operator_key
from teatree.core.models.task_cancel_source import cancel_source
from teatree.core.owner_dm.dashboard_channel import sender_identity
from teatree.utils.url_slug import SYNTHETIC_LOOP_UMBRELLA_URL

HISTORY_EXCHANGES = 6
MAX_TEXT_CHARS = 280
MAX_OPEN_WORK = 15
MAX_NAMED_WORK = 5

CONTINUING_CONVERSATION_LINE = (
    "This message continues your earlier conversation with this person; it goes on until they say stop."
)
_HISTORY_LABEL = "THREAD HISTORY"
_WORK_LABEL = "OPEN WORK"
_NAMED_WORK_LABEL = "NAMED WORK"
_TICKET_NUMBER = re.compile(r"\bticket\s*#?\s*(\d+)", re.IGNORECASE)
_ISSUE_NUMBER = re.compile(r"(?:\bissue\s*|#)(\d+)\b", re.IGNORECASE)
_ASKS_LABEL = "OPEN OWNER ASKS"
_OWNER_MESSAGE_LABEL = "OWNER MESSAGE"
_OPEN_PULL_REQUESTS = (PullRequest.State.OPEN, PullRequest.State.REVIEW_REQUESTED, PullRequest.State.APPROVED)


def message_context_lines(
    task: Task, *, channel: str, root: str, sender: str
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Required audience lines followed by optional Slack thread context for a live handoff."""
    where = (
        f"This message is from Slack user {sender} in channel {channel}, thread {root}; "
        "your answer is posted in that thread."
    )
    owner = canonical_operator_key(sender_identity(channel, sender)) if sender else ""
    return (
        (where, *audience_lines(channel)),
        guarded_section("Slack thread", lambda: thread_lines(task, channel, root, owner)),
    )


STATE_READ_LINE = (
    "The state of the factory (tasks, sessions, pull requests, cards) is read with your own tools in this turn, "
    "never answered from memory."
)


def handoff_text(task: Task, *, channel: str, root: str, sender: str, message: str) -> str:
    """What a live coordinator session is handed for a message: who asked, the thread read from Slack, the words."""
    required, thread = message_context_lines(task, channel=channel, root=root, sender=sender)
    handoff = HandoffInput(message=message, state_read_line=STATE_READ_LINE, required_sections=required)
    for section in (*required, *thread):
        if not handoff.include(section):
            return handoff.render()
    withheld_feedback_lines(task, fits=handoff.include, maximum_bytes=handoff.maximum_optional_section_bytes)
    if named := guarded_section("Named work", lambda: named_work_lines(message)):
        handoff.include("\n".join(named))
    return handoff.render()


def owner_context_lines(task: Task) -> tuple[str, ...]:
    """The conversation, the open owner asks and the turn rules; the standing rules come with every brief."""
    return (
        *conversation_context_lines(task, with_standing_rules=False),
        *guarded_section("Open owner asks", open_owner_ask_lines),
        *TURN_RULE_LINES,
    )


def conversation_context_lines(task: Task, *, with_standing_rules: bool = True) -> tuple[str, ...]:
    overlay = task.ticket.overlay
    continuing = (CONTINUING_CONVERSATION_LINE,) if task.session_continuation == Task.SessionContinuation.PARENT else ()
    return (
        *continuing,
        *instance_lines(),
        *(standing_rule_lines() if with_standing_rules else ()),
        *guarded_section("Slack thread", lambda: slack_thread_lines(task)),
        *guarded_section("Thread so far", lambda: thread_history_lines(task)),
        *guarded_section("Open work", lambda: open_work_lines(overlay)),
        *guarded_section("Recent pull requests", lambda: recent_pull_request_lines(overlay)),
        *REFERENT_RULE_LINES,
    )


def instance_lines() -> tuple[str, ...]:
    """Two instances can answer in one Slack thread, so the run states which one it speaks for."""
    return guarded_section("Factory instance", _instance_line)


def _instance_line() -> tuple[str, ...]:
    if not (name := instance_name()):
        return ()
    return (f"You speak for the factory instance {name}; name it when you say who you are.",)


def guarded_section(label: str, build: Callable[[], tuple[str, ...]]) -> tuple[str, ...]:
    """One context section, or a line saying its read failed: a bad row never stops the coordinator answering."""
    outcome = guarded_read(f"coordinator context: {label}", build, neutral=())
    if outcome.failed:
        return (clean_line(f"{label}: read failed: {type(outcome.error).__name__}: {outcome.error}", MAX_TEXT_CHARS),)
    return outcome.value


def thread_history_lines(task: Task) -> tuple[str, ...]:
    """Recent exchanges and every failed request of the conversation, oldest first, as data."""
    try:
        earlier = Task.objects.filter(ticket_id=task.ticket_id, phase=COORDINATING_PHASE, pk__lt=task.pk)
        failed = earlier
        context = task.slack_answer_context()
        if channel := context.get("channel"):
            in_channel = ThreadBinding.conversation_coordinators(overlay=task.ticket.overlay, channel=channel)
            if answers_an_admin(context):
                failed = in_channel.filter(slack_origin__asker_level=context["asker_level"])
            elif task.ticket.requested_by:
                failed = in_channel.filter(ticket__requested_by=task.ticket.requested_by)
        recent = earlier.order_by("-pk")[:HISTORY_EXCHANGES]
        turns = {turn.pk: turn for turn in recent}
        turns.update(
            (turn.pk, turn)
            for turn in failed.filter(status=Task.Status.FAILED, pk__lt=task.pk)
            if cancel_source(turn) in {"", "system"}
        )
        omitted_count = earlier.exclude(pk__in=turns).count()
        owner_dm = _recorded_owner_dm(task.slack_origin)
        exchanges = [_exchange(turns[pk], owner_dm=owner_dm) for pk in sorted(turns)]
    except DatabaseError as exc:
        return (f"Thread so far: read failed: {type(exc).__name__}: {exc}",)
    if not exchanges:
        return ("Thread so far: none (this is the first message)",)
    omitted = f"{omitted_count} earlier exchanges not listed\n" if omitted_count else ""
    return (
        "Thread so far (oldest first, read by code; resolve what the owner refers to from it, never ask them again):",
        fenced(_HISTORY_LABEL, omitted + "\n".join(exchanges)),
        data_rule(_HISTORY_LABEL),
    )


def _described(tickets: list[Ticket]) -> list[str]:
    open_prs = PullRequest.objects.filter(ticket_id__in=[t.pk for t in tickets], state__in=_OPEN_PULL_REQUESTS)
    by_ticket: dict[int, list[PullRequest]] = {}
    for pr in open_prs.order_by("pk"):
        by_ticket.setdefault(pr.ticket_id, []).append(pr)
    states = work_states(tickets)
    return [_ticket(ticket, by_ticket.get(ticket.pk, []), states[ticket.pk]) for ticket in tickets]


def open_work_lines(overlay: str) -> tuple[str, ...]:
    """The owner's unfinished tickets with their open pull requests, newest first; ``ticket N`` is the number shown."""
    try:
        work = Ticket.objects.filter(overlay=overlay) if overlay else Ticket.objects.all()
        work = work.exclude(issue_url="").exclude(issue_url__startswith=SYNTHETIC_LOOP_UMBRELLA_URL)
        work = work.exclude(state__in=Ticket.inactive_states())
        total = work.count()
        tickets = list(work.order_by("-pk")[:MAX_OPEN_WORK])
        described = _described(tickets)
    except DatabaseError as exc:
        return (f"Open work: read failed: {type(exc).__name__}: {exc}",)
    if not described:
        return ("Open work: none (read ok)",)
    if total > len(tickets):
        described.append(f"{total - len(tickets)} more open tickets not listed")
    return (
        "Open work (newest first, read by code; `ticket N` in the owner's words is the factory ticket number shown):",
        fenced(_WORK_LABEL, "\n".join(described)),
        data_rule(_WORK_LABEL),
    )


def named_work_lines(message: str) -> tuple[str, ...]:
    """Each ticket the message names as `ticket N`, `issue N` or `#N`, and the review of each merge request it links.

    Read when the message is handed over, so a review opened from the same message is never reported missing.
    """
    numbers = {int(number) for number in _ISSUE_NUMBER.findall(message)}
    pks = {int(number) for number in _TICKET_NUMBER.findall(message)}
    linked = linked_merge_requests(message)
    if not numbers and not pks and not linked:
        return ()
    try:
        named = Ticket.objects.filter(Q(pk__in=pks) | Q(issue_number__in=[str(number) for number in numbers]))
        tickets = list(named.order_by("-pk")[:MAX_NAMED_WORK])
        described = [*_described(tickets), *review_lines(linked, limit=MAX_NAMED_WORK)]
    except DatabaseError as exc:
        return (f"Named work: read failed: {type(exc).__name__}: {exc}",)
    if not described:
        return ()
    return (
        "Work the message names (read by code; answer from this, never from an older similarly titled change):",
        fenced(_NAMED_WORK_LABEL, "\n".join(described)),
        data_rule(_NAMED_WORK_LABEL),
    )


def open_owner_ask_lines() -> tuple[str, ...]:
    """The owner asks still open, from the overlay that keeps them; nothing when no overlay keeps any."""
    try:
        offered = (overlay.open_owner_ask_rows for overlay in overlay_loader.get_all_overlays().values())
        rows_of = next((hook for hook in offered if hook is not None), None)
    except ImproperlyConfigured:
        rows_of = None
    if rows_of is None:
        return ()
    if not (rows := rows_of()):
        return ("Open owner asks: none (read ok)",)
    return (
        "Open owner asks (newest first, read by code; each names its id and the command that shows its full record):",
        fenced(_ASKS_LABEL, "\n".join(rows)),
        data_rule(_ASKS_LABEL),
    )


def _recorded_owner_dm(origin: object) -> str:
    if not isinstance(origin, dict) or not answers_an_admin(origin):
        return ""
    channel = origin.get("channel")
    return channel if isinstance(channel, str) and is_direct_message_channel(channel) else ""


def _recovered_owner_question(origin: object, owner_dm: str) -> str:
    # Admin DMs share a standing ticket, so only the task's own recorded audience can authorize this recovery.
    if not isinstance(origin, dict) or not owner_dm or _recorded_owner_dm(origin) != owner_dm:
        return ""
    question = origin.get("question")
    return clean_line(question, None) if isinstance(question, str) else ""


def _exchange(turn: Task, *, owner_dm: str) -> str:
    fenced_owner = next(iter(unfenced(_OWNER_MESSAGE_LABEL, turn.execution_reason)), None)
    if fenced_owner is None:
        owner = _recovered_owner_question(turn.slack_origin, owner_dm) or "(message not recorded)"
    else:
        owner = clean_line(fenced_owner, None)
    reply = _reply(turn) or "(no reply recorded)"
    return f"owner: {owner}\nyou: {_cut(reply)}"


def _reply(turn: Task) -> str:
    for attempt in turn.attempts.effective().order_by("-pk"):
        if text := answer_text((attempt.result or {}).get("answer")):
            return text
    return ""


def _ticket(ticket: Ticket, open_prs: list[PullRequest], state: WorkState) -> str:
    parts = [f"ticket {ticket.pk}", _cut(listed_ticket_title(ticket), 100), str(ticket.state)]
    parts.extend(f"PR {pr.repo}#{pr.iid} {pr.state}" for pr in open_prs)
    parts.extend(state_parts(ticket, state, has_open_pull_request=bool(open_prs)))
    return " | ".join(parts)


def _cut(text: str, limit: int = MAX_TEXT_CHARS) -> str:
    return clean_line(text, limit)
