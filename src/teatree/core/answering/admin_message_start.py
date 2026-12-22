"""An admin's message to the coordinator starts tickets: the one public door, and the message behind a run.

The run is named by the broker that bound it, never by an argument; the message is read back from the incoming row
the Slack listener or the dashboard stored, and its sender is ranked an admin again when the message is used.
"""

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from functools import partial
from typing import NoReturn

from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from teatree.core.answering.coordinator_actions import unquoted_words
from teatree.core.answering.thread_links import ThreadUnreadError, links_given_before
from teatree.core.backend_factory import messaging_from_overlay
from teatree.core.backend_protocols import MessagingBackend
from teatree.core.intake.standing_start import start_on_standing_yes
from teatree.core.modelkit.gate_registry import get_resolver
from teatree.core.modelkit.phases import is_coordinating
from teatree.core.modelkit.ticket_card_title import safe_ticket_card_title
from teatree.core.models import PendingChatInjection, SessionCommand, Task, Ticket
from teatree.core.models.acting_admin import set_acting_admin
from teatree.core.models.asker import asker_is_admin
from teatree.core.models.errors import InvalidTransitionError
from teatree.core.models.thread_binding import slack_command_id
from teatree.core.models.ticket_start_record import (
    LIVE_MESSAGE_SECONDS,
    StartSource,
    approve_start_once,
    is_live_message,
    never_start,
    start_approval,
)
from teatree.core.overlay_loader import get_all_overlays
from teatree.core.owner_dm.dashboard_channel import messaging_for_channel, on_dashboard, sender_identity, standing_in
from teatree.types import AskerLevel
from teatree.url_classify import find_forge_refs
from teatree.utils.url_slug import issue_url_forms, pr_ref_from_url

STARTS_PER_CALL = 20
ROUTE = "only an admin's message to the coordinator starts a ticket"
_INTENT_CHARS = 500
_URL = re.compile(r"https?://\S+")
_REPO_REF = re.compile(r"(?<![\w/.-])[\w.-]+(?:/[\w.-]+)+#\d+")
_BARE_NUMBER = re.compile(r"(?<![\w.#-])#?(\d{1,12})(?![\w-]|\.\d)")


class AdminStartRefusedError(Exception):
    """The call is refused whole; nothing was written."""


def _refuse(why: str) -> NoReturn:
    msg = f"{ROUTE}: {why}"
    raise AdminStartRefusedError(msg)


@dataclass(frozen=True, slots=True)
class AdminStartMessage:
    sender: str
    channel: str
    ts: str
    words: str
    thread_ts: str = ""
    overlay: str = ""

    @property
    def by(self) -> str:
        where = "dashboard" if on_dashboard(self.channel) else "slack"
        return f"admin-{where}:{self.sender}:{self.channel}:{self.ts}"

    @staticmethod
    def chat_of(channel: str, overlay: str) -> MessagingBackend | None:
        return messaging_for_channel(channel, overlay, lambda name: messaging_from_overlay(name or None))


class StartStatus(StrEnum):
    STARTED = "started"
    ALREADY_STARTED = "already started"
    REFUSED = "refused"


@dataclass(frozen=True, slots=True)
class StartOutcome:
    ref: str
    status: StartStatus
    detail: str


@dataclass(frozen=True, slots=True)
class _Names:
    links: frozenset[str]
    numbers: frozenset[str]
    thread_links: frozenset[str] = frozenset()


def start_tickets(task_pk: int, refs: Sequence[str], *, reason: str = "") -> list[StartOutcome]:
    """Approve and begin planning each ticket *refs* name, for the coordinator run *task_pk*; one outcome per ref.

    The admin's message behind the run is read here, never passed in. A ticket starts only when that message names it:
    by its issue link or ``owner/repo#n``, or by a number that reads as one ticket; a reply in a thread also names the
    issue links that thread gave before it. One an admin answered never on needs its link in their own words, and so
    does an issue with no ticket yet. Re-running changes nothing.
    """
    message = _message_behind(task_pk)
    wanted = list(dict.fromkeys(ref.strip() for ref in refs if ref.strip()))
    if not wanted:
        _refuse("name at least one ticket")
    if len(wanted) > STARTS_PER_CALL:
        _refuse(f"at most {STARTS_PER_CALL} tickets per call, got {len(wanted)}")
    names = _names_in(message.words)
    if not all(_named_by_words(ref, names) for ref in wanted):
        names = _with_thread_links(names, message)
    return [_start_one(ref, message, names, reason.strip()[:_INTENT_CHARS]) for ref in wanted]


def _message_behind(task_pk: int) -> AdminStartMessage:
    task = Task.objects.select_related("ticket").filter(pk=task_pk).first()
    if task is None or not is_coordinating(task.phase):
        _refuse("this session is not a coordinator run")
    if task.status != Task.Status.CLAIMED:
        _refuse("this coordinator run is over")
    if not asker_is_admin(task.slack_answer_context()):
        _refuse("the message behind this run was not an admin's")
    if (stored := _stored_message(task)) is None:
        _refuse("no stored message of an admin was delivered to this run while it was fresh")
    row, words = stored
    try:
        rank = get_resolver("asker_level")
    except KeyError:
        _refuse("the identity check is not available")
    chat_standing = partial(rank, row.user_id, AdminStartMessage.chat_of(row.channel, row.overlay))
    if standing_in(row.channel, row.user_id, chat_standing) != AskerLevel.ADMIN:
        _refuse("the sender of that message is not an admin")
    return AdminStartMessage(
        row.user_id, row.channel, row.slack_ts, unquoted_words(words), thread_ts=row.thread_ts, overlay=row.overlay
    )


def _stored_message(task: Task) -> tuple[PendingChatInjection, str] | None:
    """The newest message that reached *task* and that the listener stored, with every word of its batch."""
    delivered = SessionCommand.objects.filter(task=task, outcome__in=SessionCommand.REACHED_THE_RUN).order_by("-pk")
    since = (task.created_at or timezone.now()) - timedelta(seconds=LIVE_MESSAGE_SECONDS)
    rows = PendingChatInjection.objects.filter(received_at__gte=since).exclude(user_id="")
    stored = {slack_command_id(row.overlay, row.channel, row.slack_ts): row for row in rows}
    found = ((stored[command.command_id], command.text) for command in delivered if command.command_id in stored)
    return next(((row, words) for row, words in found if _read_fresh(row)), None)


def _read_fresh(row: PendingChatInjection) -> bool:
    return is_live_message(row.slack_ts, read_at=row.received_at.timestamp())


def _start_one(ref: str, message: AdminStartMessage, names: _Names, reason: str) -> StartOutcome:
    try:
        ticket = Ticket.objects.resolve(ref)
    except Ticket.DoesNotExist:
        ticket = Ticket.objects.matching_issue(ref).order_by("pk").first() if _URL.fullmatch(ref) else None
        if ticket is None:
            return _start_fresh_issue(ref, message, names)
    if (unnamed := _unnamed(ref, ticket, names)) is not None:
        return unnamed
    with transaction.atomic():
        ticket = Ticket.objects.select_for_update().get(pk=ticket.pk)
        if (settled := _settled(ref, ticket, names)) is not None:
            return settled
        approved_before = start_approval(ticket) is not None
        if not approved_before:
            approve_start_once(
                ticket,
                by=message.by,
                source=StartSource.ADMIN_MESSAGE,
                overriding_never=never_start(ticket) is not None,
            )
            ticket = Ticket.objects.select_for_update().get(pk=ticket.pk)
        set_acting_admin(ticket.pk, sender_identity(message.channel, message.sender))
        if ticket.set_aside_from() is not None:
            ticket.bring_back()
            ticket.save(update_fields=["state", "extra"])
    start_on_standing_yes(ticket)
    return _plan_started_ticket(ref, ticket, reason, approved_before=approved_before)


def _start_fresh_issue(ref: str, message: AdminStartMessage, names: _Names) -> StartOutcome:
    """An issue no ticket owns starts only from its link in the admin's own words, through the overlay's start hook."""
    linked = _URL.fullmatch(ref) and pr_ref_from_url(ref) is None and set(_link_forms(ref)) & names.links
    if not linked:
        return StartOutcome(
            ref, StartStatus.REFUSED, "no ticket matches it; to start an issue with no ticket, give its issue link"
        )
    if (start := _linked_issue_starter()) is None:
        return StartOutcome(ref, StartStatus.REFUSED, "no ticket matches it, and no overlay starts an issue by link")
    started = start(ref, by=message.by)
    if isinstance(started, str):
        return StartOutcome(ref, StartStatus.REFUSED, f"{ref}: {started}")
    set_acting_admin(started.ticket_id, sender_identity(message.channel, message.sender))
    return StartOutcome(ref, StartStatus.STARTED, f"{_title(started.ticket)}: planning is queued as TODO-{started.pk}")


def _linked_issue_starter() -> Callable[..., Task | str] | None:
    try:
        overlays = list(get_all_overlays().values())
    except ImproperlyConfigured:
        return None
    return next((hook for overlay in overlays if (hook := overlay.start_linked_issue)), None)


def _settled(ref: str, ticket: Ticket, names: _Names) -> StartOutcome | None:
    """The outcome of a ticket that needs nothing written, or ``None`` when its start or its planning is still owed."""
    title = _title(ticket)
    if ticket.is_conversation() or ticket.role != Ticket.Role.AUTHOR:
        return StartOutcome(ref, StartStatus.REFUSED, f"{title} has no work to start: it is not an author ticket")
    if never_start(ticket) is not None and not _linked(ticket, names.links):
        return StartOutcome(
            ref, StartStatus.REFUSED, f"{title}: an admin answered never; only a message with its issue link starts it"
        )
    if (past := _past_planning(ref, ticket)) is not None:
        return past
    if start_approval(ticket) is not None and ticket.state == Ticket.State.WORK_STARTED and ticket.tasks.exists():
        return StartOutcome(ref, StartStatus.ALREADY_STARTED, f"{title} was approved before")
    return None


def _past_planning(ref: str, ticket: Ticket) -> StartOutcome | None:
    """A ticket beyond planning has nothing to start; one set aside is revived only from an early state."""
    if (earlier := ticket.set_aside_from()) is None:
        if ticket.state in Ticket.EARLY_STATES:
            return None
        return StartOutcome(ref, StartStatus.ALREADY_STARTED, f"{_title(ticket)} is already {ticket.state}")
    if earlier not in Ticket.EARLY_STATES:
        return StartOutcome(
            ref, StartStatus.REFUSED, f"{_title(ticket)} was set aside from {earlier}, so there is nothing to start"
        )
    return None


def _plan_started_ticket(ref: str, ticket: Ticket, reason: str, *, approved_before: bool) -> StartOutcome:
    title = _title(ticket)
    try:
        planning = ticket.begin_planning_if_early_author(intent=reason)
    except InvalidTransitionError as refused:
        return StartOutcome(ref, StartStatus.REFUSED, f"{title} is approved, but planning was refused: {refused}")
    if planning is None:
        return StartOutcome(ref, StartStatus.REFUSED, f"{title} is approved, but it is {ticket.state}, not plannable")
    earlier = " was approved earlier and its planning had not begun:" if approved_before else ":"
    return StartOutcome(ref, StartStatus.STARTED, f"{title}{earlier} planning is queued as TODO-{planning.pk}")


def _title(ticket: Ticket) -> str:
    named = safe_ticket_card_title(ticket.card_description, ticket.extra, ticket.issue_url, url=ticket.issue_url)
    return f"ticket {ticket.pk} ({named})"


def _names_in(words: str) -> _Names:
    """What the admin's words name: issue links and ``owner/repo#n``, and bare numbers."""
    links = {form for ref in (*find_forge_refs(words), *_REPO_REF.findall(words)) for form in _link_forms(ref)}
    bare = _REPO_REF.sub(" ", _URL.sub(" ", words))
    return _Names(frozenset(links), frozenset(_BARE_NUMBER.findall(bare)))


def _named_by_words(ref: str, names: _Names) -> bool:
    return bool(set(_link_forms(ref)) & names.links) or ref.lstrip("#") in names.numbers


def _with_thread_links(names: _Names, message: AdminStartMessage) -> _Names:
    """*names* with every spelling of the issue links the message's thread gave before it, apart from its own words."""
    try:
        refs = links_given_before(
            message.chat_of(message.channel, message.overlay),
            channel=message.channel,
            thread_ts=message.thread_ts,
            before_ts=message.ts,
            sender=message.sender,
        )
    except ThreadUnreadError as unread:
        _refuse(str(unread))
    return _Names(names.links, names.numbers, frozenset(form for ref in refs for form in _link_forms(ref)))


def _linked(ticket: Ticket, links: frozenset[str]) -> bool:
    return bool(({*_link_forms(ticket.issue_url.rstrip("/")), ticket.repo_namespaced_key} - {""}) & links)


def _link_forms(ref: str) -> tuple[str, ...]:
    """Every spelling of an issue link, so ``/-/issues/`` and ``/-/work_items/`` name the same issue."""
    return issue_url_forms(ref) if _URL.fullmatch(ref) else (ref,)


def _numbered_by(ticket: Ticket, names: _Names) -> list[int]:
    """For each number in the words that reads as this ticket's id or issue number: how many tickets it reads as."""
    return [
        Ticket.objects.filter(Q(pk=int(number)) | Q(issue_number=number)).count()
        for number in names.numbers
        if number in {str(ticket.pk), ticket.issue_number}
    ]


def _unnamed(ref: str, ticket: Ticket, names: _Names) -> StartOutcome | None:
    """A refusal when the admin's words do not name *ticket*."""
    counts = _numbered_by(ticket, names)
    if _linked(ticket, names.links | names.thread_links) or 1 in counts:
        return None
    why = (
        "the number names more than one ticket, say the issue link"
        if counts
        else "the message does not name this ticket; name it by its issue link, owner/repo#n or its number"
    )
    return StartOutcome(ref, StartStatus.REFUSED, f"{_title(ticket)}: {why}")
