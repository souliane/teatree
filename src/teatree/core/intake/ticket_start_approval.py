"""The one start card: an admin answers yes, not now, never or on hold before any work on a ticket begins.

A held ticket with a recorded work repository is asked once per generation, one pending card at a time
while a seat is free. A second answer to an applied card changes nothing. A card a person dismissed is asked again
only once the facts of the check before asking changed. A branch's placeholder row stays held and is never asked about.
Words that name no option are read by a model; what it cannot read goes to the coordinator and is never asked again.
"""

import datetime as dt
import logging
from collections.abc import Callable
from dataclasses import dataclass
from functools import cache, partial
from typing import cast

from django.db import transaction
from django.utils import timezone
from django_fsm import can_proceed

import teatree.core.intake.budget as intake_budget
from teatree.core.answering.card_order import Carrier, coordinator_carrier, settle_as_order
from teatree.core.asking import ladder
from teatree.core.factory.report import ReportKind, clear, report
from teatree.core.forge_url import PlaceholderRow
from teatree.core.intake.concurrency import resolve_intake_concurrency
from teatree.core.intake.issue_not_planned import close_issue_not_planned
from teatree.core.intake.standing_start import start_on_standing_yes
from teatree.core.intake.start_card_options import READ_KEY, TICKET_KEY, Verb, order_moves, read_again_next_pass
from teatree.core.intake.start_exclusion import excluding_label
from teatree.core.intake.ticket_assessment import Assessment, Recommendation, assessment_before_asking, fitted_card
from teatree.core.intake.ticket_assessment_facts import facts_key, merged_requests, read_facts, related_work_merged
from teatree.core.intake.ticket_repos import TicketRepos
from teatree.core.modelkit.gate_registry import START_CARD_PRIORITY, get_resolver
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import QuestionCard
from teatree.core.models import DeferredQuestion, Ticket
from teatree.core.models.acting_admin import acting_admin_for, record_acting_admin
from teatree.core.models.known_issue import KnownIssue
from teatree.core.models.owner_card_subject import ticket_subject
from teatree.core.models.question_repeat import dismissal_stands
from teatree.core.models.question_subject import may_ask_again
from teatree.core.models.ticket_dm_thread import TicketDmPost, TicketDmThread
from teatree.core.models.ticket_start_record import (
    APPROVAL_KEY,
    NEVER_KEY,
    SELF_REPAIR_APPROVER,
    SelfRepair,
    StartCard,
    StartSource,
    approve_start,
    never_start,
    refuse_start_forever,
    start_approval,
    start_refusal,
    starts_without_approval,
)
from teatree.core.models.ticket_wanted_record import overrule, refusing_verdict
from teatree.core.overlay_loader import get_all_overlays
from teatree.core.owner_dm.card_followups import refresh_posted_card
from teatree.request_cache import request_scope
from teatree.types import START_TICKET_CARD, AdminCardKind

logger = logging.getLogger(__name__)

#: Admins answer start cards one at a time, whatever room the intake budget leaves.
START_CARDS_AT_ONCE = 1
PREFIX = AdminCardKind.START.value
MARKER = START_TICKET_CARD
RE_ASK_AFTER = dt.timedelta(hours=24)
INTENT_KEY, NOT_NOW_KEY = "start_intent", "not_now_at"
ISSUE_CLOSED_KEY = "issue_closed"
#: When the facts of a dismissed card were last read and found unchanged; the next read is a day after it.
FACTS_READ_KEY = "facts_read_at"
_QUESTION = "May I start this ticket?"


def _rows(ticket: Ticket) -> "list[DeferredQuestion]":
    return list(DeferredQuestion.objects.filter(dedupe_marker__startswith=StartCard.marker(ticket)).order_by("-pk"))


def asked_a_day_ago(row: DeferredQuestion, now: dt.datetime) -> bool:
    """Answered not now a day ago, or dismissed unanswered a day before its facts were last read: checked again."""
    if (not_now := row.evidence.get(NOT_NOW_KEY)) is not None:
        return now - dt.datetime.fromisoformat(str(not_now)) >= RE_ASK_AFTER
    if row.answered_at is not None or row.dismissed_at is None:
        return False
    read = row.evidence.get(FACTS_READ_KEY)
    return now - (dt.datetime.fromisoformat(str(read)) if read else row.dismissed_at) >= RE_ASK_AFTER


def _facts(key: str) -> tuple[tuple[str, str], ...]:
    """What the card rests on: the digest of the facts the check before asking read."""
    return (("facts", key),)


def _dismissed_on_the_same_facts(rows: "list[DeferredQuestion]", key: str, *, complete: bool) -> bool:
    """A person dismissed the latest card on facts that have not changed: it stays dismissed, read again in a day."""
    if not rows or not dismissal_stands(rows[0], _facts(key), complete=complete):
        return False
    rows[0].refresh_from_db(fields=["evidence"])
    rows[0].evidence |= {FACTS_READ_KEY: timezone.now().isoformat()}
    rows[0].save(update_fields=["evidence"])
    return True


def _due(rows: "list[DeferredQuestion]", ticket: Ticket, now: dt.datetime) -> bool:
    """Whether a new card is owed: none yet, a hold released since the last, one asked a day ago or one withdrawn."""
    latest = rows[0] if rows else None
    if latest is None:
        return True
    if latest.is_pending:
        return False
    if ticket.released_from_hold_since(latest.created_at):
        return True
    if latest.answered_at is not None and latest.applied_at is None:
        return False
    return asked_a_day_ago(latest, now) or (latest.dismissed_at is not None and may_ask_again(latest, ticket))


def free_start_seats() -> int:
    """The factory's free start-card seats, at most one card at a time."""
    hooks = (hook for overlay in get_all_overlays().values() if (hook := overlay.intake_free_seats) is not None)
    if (free := next(hooks, None)) is None:
        return START_CARDS_AT_ONCE
    return min(START_CARDS_AT_ONCE, int(free("", resolve_intake_concurrency())))


class SeatCountUnreadError(RuntimeError):
    """The sweep's seat count failed: the whole pass fails, never one ticket's card."""


@dataclass(frozen=True, slots=True)
class _StartSeats:
    free: int
    reserved_for: frozenset[str]

    def for_ticket(self, ticket: Ticket) -> int:
        return self.free if not self.reserved_for or intake_budget.seat_name(ticket) in self.reserved_for else 0


@request_scope()
def _free_seats_reading(*, count: Callable[[], int]) -> _StartSeats:
    free = count()
    if free <= 0:
        return _StartSeats(free, frozenset())
    priority = get_resolver(START_CARD_PRIORITY)("", resolve_intake_concurrency())
    return _StartSeats(free, frozenset(cast("tuple[str, ...]", priority)))


def _pass_seats(*, count: Callable[[], int]) -> _StartSeats:
    try:
        return _free_seats_reading(count=count)
    except Exception as error:
        msg = "the free start seats could not be counted"
        raise SeatCountUnreadError(msg) from error


def _has_no_repository(ticket: Ticket) -> bool:
    return not TicketRepos.of(ticket).decided


def pending_start_cards(*, forge_seat: bool = False) -> int:
    """The pending start cards; a *forge_seat* ignores legacy cards for tickets without a recorded work repository."""
    rows = list(
        DeferredQuestion.owner_pending().filter(dedupe_marker__startswith=PREFIX).values_list("evidence", flat=True)
    )
    if not forge_seat:
        return len(rows)
    ticket_ids = {evidence.get(TICKET_KEY) for evidence in rows if isinstance(evidence, dict)} - {None}
    seatless = {ticket.pk for ticket in Ticket.objects.filter(pk__in=ticket_ids) if _has_no_repository(ticket)}
    return sum(1 for evidence in rows if not (isinstance(evidence, dict) and evidence.get(TICKET_KEY) in seatless))


def _card(ticket: Ticket, *, line: str, found: Assessment) -> QuestionCard:
    """The start card: where it is and its size, the check's four answers, its advice and the links it found."""
    repo = ", ".join(ticket.repos)
    return QuestionCard(
        decision=AdminDecision.PRODUCT_SCOPE,
        checked=(
            f"It is in {repo}.",
            "Its size is not estimated before planning.",
            *found.lines(room=2),
        ),
        blocker="Work on a ticket starts only on an admin's yes.",
        why=found.advice(),
        options=Verb.options(first=Verb.advised(found.recommendation)),
        about=ticket_subject(ticket),
        links=found.links(),
        material=_facts(found.verdict.key),
    ).with_quote(_QUESTION, line)


def _start_card(ticket: Ticket, *, intent: str, assessment: Assessment) -> QuestionCard:
    line = (intent.strip() or ticket.card_description or "No description is recorded.").splitlines()[0]
    return fitted_card(assessment, lambda found: _card(ticket, line=line, found=found), _QUESTION)


def _due_for_start_decision(ticket: Ticket, rows: "list[DeferredQuestion]") -> bool:
    """Whether a held author ticket is due for a standing approval check or a start card."""
    return (
        ticket.role == Ticket.Role.AUTHOR
        and ticket.state not in Ticket.inactive_states()
        and start_refusal(ticket) is not None
        and never_start(ticket) is None
        and not ticket.is_conversation()
        and not PlaceholderRow.holds(ticket.issue_url)
        and not StartCard.never_raised_for(ticket)
        and _due(rows, ticket, timezone.now())
    )


def _withdraw_pending(rows: "list[DeferredQuestion]", reason: str = "the ticket starts with no start card") -> None:
    """A card still out for a ticket that is never asked about, such as a legacy loop row's, is withdrawn."""
    for row in rows:
        if row.is_pending:
            row.mark_stale(reason, resolver_id="start_card")


def _checked_with_a_seat(ticket: Ticket, rows: "list[DeferredQuestion]", *, free: int) -> Assessment | None:
    """The check before asking, run only while a card seat is free."""
    return None if pending_start_cards(forge_seat=True) >= free else _checked(ticket, rows)


def _checked(ticket: Ticket, rows: "list[DeferredQuestion]") -> Assessment | None:
    """The check before asking; ``None`` while it runs, or while a person's dismissal on the same facts stands."""
    found = assessment_before_asking(ticket)
    if found is None or _dismissed_on_the_same_facts(rows, found.verdict.key, complete=not found.read_failed):
        return None
    return found


def _ask(ticket: Ticket, *, seats: Callable[[], int], intent: str = "") -> DeferredQuestion | None:
    """A new start card of *ticket* when one is owed, else its latest; ``None`` with no seat or a standing dismissal."""
    rows = _rows(ticket)
    pending = next((row for row in rows if row.is_pending), None)
    if pending is not None and (start_refusal(ticket) is None or StartCard.never_raised_for(ticket)):
        _withdraw_pending(rows)
        return None
    due = _due_for_start_decision(ticket, rows)
    if reason := _out_of_the_factorys_hands(ticket, acting=pending is not None or due):
        _withdraw_pending(rows, reason)
        return None
    if (pending is not None or due) and (
        _started_on_standing_yes(ticket, pending, intent) or _started_once_checked(ticket, rows, pending, intent)
    ):
        return None
    if not due:
        return rows[0] if rows else None
    free = seats()
    assessment = _checked_with_a_seat(ticket, rows, free=free)
    if assessment is None or _settled_as_not_needed(ticket, assessment):
        return None
    return _record_start_card(ticket, intent=intent, assessment=assessment, generation=len(rows), free=free)


def _out_of_the_factorys_hands(ticket: Ticket, *, acting: bool) -> str:
    """Why *ticket* is neither started nor asked about: no recorded repository, or, before acting, an exclude label."""
    if _has_no_repository(ticket):
        return "the ticket has no recorded work repository"
    label = excluding_label(ticket) if acting else ""
    return f"its issue is labelled {label}, which the intake excludes" if label else ""


def _record_start_card(
    ticket: Ticket, *, intent: str, assessment: Assessment, generation: int, free: int
) -> DeferredQuestion | None:
    with transaction.atomic():
        ticket = Ticket.objects.select_for_update().get(pk=ticket.pk)
        if _has_no_repository(ticket) or pending_start_cards(forge_seat=True) >= free:
            return None
        row = ladder.ask(
            _QUESTION,
            card=_start_card(ticket, intent=intent, assessment=assessment),
            marker=f"{StartCard.marker(ticket)}{generation}",
        ).row
        if not StartCard.is_out(ticket):
            msg = f"question {row.pk} is no pending admin card"
            raise RuntimeError(msg)
        row.evidence |= {TICKET_KEY: ticket.pk, INTENT_KEY: intent}
        row.save(update_fields=["evidence"])
    return row


def _settled_as_not_needed(ticket: Ticket, assessment: Assessment) -> bool:
    """A follow-up the factory recorded for itself that its check found not needed on confirmed facts asks nobody."""
    if (
        assessment.recommendation is not Recommendation.CLOSE_AS_DONE
        or refusing_verdict(Ticket.objects.get(pk=ticket.pk)) is None
        or not StartCard.own_follow_up(ticket)
    ):
        return False
    by = f"{SELF_REPAIR_APPROVER}: its check before asking found it {assessment.verdict.in_words}"
    refuse_start_forever(ticket, by=by, source=StartSource.OWN_CHECK)
    logger.info("Ticket %s is never started: %s", ticket.pk, by)
    return True


def _started_once_checked(
    ticket: Ticket, rows: "list[DeferredQuestion]", pending: DeferredQuestion | None, intent: str
) -> bool:
    """A standing yes that waits for the check starts *ticket* with a free intake seat once the check clears it.

    The yes itself comes only from the forge's facts the standing yes reads (who holds the issue, and who assigned it):
    the check, and merged work it finds, can hold a start back, never authorise one; a check whose forge reads went
    unanswered holds it too, so an unread list of related requests never reads as no merged work. Seats are read
    afresh for each.
    """
    if (
        _answered_not_now(rows)
        or not start_on_standing_yes(ticket, dry_run=True)
        or _pass_seats(count=free_start_seats).for_ticket(ticket) <= 0
    ):
        return False
    if not _check_clears_the_start(_checked(ticket, rows)) or not start_on_standing_yes(ticket, checked=True):
        return False
    if pending is not None:
        pending.mark_stale("started on an admin's standing yes once its check cleared it", resolver_id="start_card")
    ticket.refresh_from_db()
    start_or_ask(ticket, intent=intent)
    return True


def _answered_not_now(rows: "list[DeferredQuestion]") -> bool:
    """The latest answered card says not now: only an admin's new answer starts the ticket, never the standing yes."""
    answered = next((row for row in rows if row.answered_at is not None), None)
    return answered is not None and answered.evidence.get(NOT_NOW_KEY) is not None


def _check_clears_the_start(found: Assessment | None) -> bool:
    """A check clears a start only on facts read in full that advise it, with no merged work among them."""
    return (
        found is not None
        and not found.read_failed
        and found.recommendation is Recommendation.START
        and not merged_requests(found.facts)
        and not related_work_merged(found.facts)
    )


def start_own_repair(ticket: Ticket, *, intent: str = "") -> None:
    """The factory's own repair is never carded: it starts unless the deployment holds it or a dismissal stands.

    A monitor ticket starts while no other is open, a loop's row at once; a card still out for either is withdrawn.
    """
    rows = _rows(ticket)
    _withdraw_pending(rows, "the factory's own repair raises no start card")
    if SelfRepair.held(ticket) or _a_dismissal_stands(ticket, rows):
        return
    with transaction.atomic():
        if SelfRepair.approve(ticket):
            ticket.begin_planning_if_early_author(intent=intent)


def _a_dismissal_stands(ticket: Ticket, rows: "list[DeferredQuestion]") -> bool:
    """A person dismissed the ticket's latest start card on facts the forge still reads the same."""
    if not rows or rows[0].dismissed_at is None:
        return False
    read = read_facts(ticket)
    return _dismissed_on_the_same_facts(rows, facts_key(read.facts), complete=not read.failed)


def _started_on_standing_yes(ticket: Ticket, pending: DeferredQuestion | None, intent: str) -> bool:
    if not start_on_standing_yes(ticket, throttled=True):
        return False
    if pending is not None:
        pending.mark_stale("started on an admin's standing yes", resolver_id="start_card")
    ticket.refresh_from_db()
    start_or_ask(ticket, intent=intent)
    return True


def _ask_or_report(ticket: Ticket, *, seats: Callable[[], _StartSeats], intent: str = "") -> DeferredQuestion | None:
    """The one ask: a card that cannot be raised is undone and reported against its ticket, never raised."""
    if SelfRepair.filed(ticket) or SelfRepair.held(ticket):
        start_own_repair(ticket, intent=intent)
        return None
    try:
        return _ask(ticket, seats=lambda: seats().for_ticket(ticket), intent=intent)
    except SeatCountUnreadError:
        raise
    except Exception:
        logger.warning("The start card of ticket %s was not raised", ticket.pk, exc_info=True)
        report(
            ReportKind.START_CARD_NOT_RAISED,
            subject=str(ticket.pk),
            summary=f"no start card could be raised for ticket {ticket.pk}",
        )
        return None


def start_or_ask(ticket: Ticket, *, intent: str = "") -> DeferredQuestion | None:
    """Begin planning *ticket* when its start is already approved; otherwise its start card when one is owed."""
    if start_refusal(ticket) is None:
        ticket.begin_planning_if_early_author(intent=intent)
        return None
    return _ask_or_report(ticket, seats=partial(_free_seats_reading, count=free_start_seats), intent=intent)


def add_finding(ticket: Ticket, *, intent: str) -> None:
    """Show a further finding on *ticket*'s pending start card, and edit the posted card so the admin sees it."""
    row = next((row for row in _rows(ticket) if row.is_pending), None)
    card = QuestionCard.from_row(row.evidence, row.options_json) if row is not None else None
    if row is None or card is None:
        return
    shown = f"{card.quoted}; {intent}".strip("; ")
    row.evidence |= {"quoted": card.with_quote(row.question, shown).quoted, INTENT_KEY: shown}
    row.save(update_fields=["evidence"])
    refresh_posted_card(row)


@read_again_next_pass
def apply_answer(row: DeferredQuestion) -> bool:
    """Act on an admin's answer once, outside any write transaction: a model may read their words first."""
    if not row.answered_by_an_admin or row.applied_at is not None:
        return False
    ticket = Ticket.objects.filter(pk=row.evidence.get(TICKET_KEY)).first()
    if ticket is None:
        return True
    verb = Verb.read(row)
    if verb is None:
        return bool(settle_as_order(row, _coordinator(row, ticket)))
    with transaction.atomic():
        locked = DeferredQuestion.objects.select_for_update().get(pk=row.pk)
        if locked.applied_at is not None:
            return False
        by = acting_admin_for(locked) or "admin"
        match verb:
            case Verb.YES:
                _start(ticket, locked, by=by)
            case Verb.NOT_NOW:
                locked.evidence |= {NOT_NOW_KEY: timezone.now().isoformat()}
            case Verb.NEVER:
                refuse_start_forever(ticket, by=by)
            case Verb.ON_HOLD:
                _hold(ticket, locked, by=by)
        locked.evidence |= {READ_KEY: verb.value}
        locked.applied_at = timezone.now()
        locked.save(update_fields=["evidence", "applied_at"])
    return True


def _coordinator(row: DeferredQuestion, ticket: Ticket) -> Carrier:
    options = "; ".join(option.label for option in Verb.shown(row))
    return coordinator_carrier(
        overlay=ticket.overlay,
        ticket_id=ticket.pk,
        key="start-card-reply",
        summary=f"Settle the start of ticket {ticket.pk} as the admin's words on start card #{row.pk} say",
        brief=(
            f"The admin answered start card #{row.pk} for ticket {ticket.pk} ({ticket.issue_url}) with the message "
            f"above. It reads as none of the card's options ({options}), so nothing was applied and no card asks "
            f"again. {order_moves(row)}"
        ),
    )


def _hold(ticket: Ticket, row: DeferredQuestion, *, by: str) -> None:
    ticket.refresh_from_db()
    if can_proceed(ticket.put_on_hold):
        ticket.put_on_hold(reason=f"answered on hold on start card #{row.pk}", by=by)
        ticket.save()


def _start(ticket: Ticket, row: DeferredQuestion, *, by: str) -> None:
    approve_start(ticket, by=by, source=StartSource.CARD)
    overrule(ticket, by=by)
    record_acting_admin(row, ticket.pk)
    continue_in_the_card_thread(row, ticket.pk)
    if row.answered_at is not None:
        ticket.release_wait(set_before=row.answered_at)
    ticket.refresh_from_db()
    ticket.begin_planning_if_early_author(intent=str(row.evidence.get(INTENT_KEY, "")))


def continue_in_the_card_thread(card: DeferredQuestion, ticket_id: int) -> None:
    """The start card's thread becomes the ticket's thread, so its planning questions are asked under it."""
    if not (card.slack_channel and card.slack_ts):
        return
    thread, created = TicketDmThread.objects.get_or_create(
        ticket_id=ticket_id, defaults={"channel": card.slack_channel, "root_ts": card.slack_ts}
    )
    if created:
        TicketDmPost.objects.get_or_create(
            channel=card.slack_channel,
            slack_ts=card.slack_ts,
            defaults={"thread": thread, "generation": thread.generation, "question": card},
        )


def _close_refused_issue(ticket: Ticket) -> bool:
    """Close the forge issue of a ticket answered never, once."""
    if (record := never_start(ticket)) is None or record.get(ISSUE_CLOSED_KEY):
        return False
    if outcome := close_issue_not_planned(ticket.issue_url, overlay=ticket.overlay):
        ticket.merge_extra(merge_into_dicts={NEVER_KEY: {ISSUE_CLOSED_KEY: outcome}})
    return outcome == "closed"


def _awaits_a_card(ticket: Ticket) -> bool:
    return (
        ticket.state not in Ticket.inactive_states()
        and start_approval(ticket) is None
        and never_start(ticket) is None
        and not starts_without_approval(ticket)
        and not SelfRepair.filed(ticket)
        and not SelfRepair.held(ticket)
        and not PlaceholderRow.holds(ticket.issue_url)
        and not _has_no_repository(ticket)
        and not StartCard.is_out(ticket)
    )


def _clear_reports_of_tickets_that_need_no_card() -> None:
    prefix = f"{ReportKind.START_CARD_NOT_RAISED}:"
    open_rows = KnownIssue.objects.filter(kind=ReportKind.START_CARD_NOT_RAISED, resolved_at__isnull=True)
    for fingerprint in open_rows.values_list("fingerprint", flat=True):
        ticket_pk = int(fingerprint.removeprefix(prefix))
        ticket = Ticket.objects.filter(pk=ticket_pk).first()
        if ticket is None or not _awaits_a_card(ticket):
            clear(ReportKind.START_CARD_NOT_RAISED, subject=str(ticket_pk))


def _unbounded() -> bool:
    return False


def sweep(*, spent: Callable[[], bool] = _unbounded) -> int:
    """Ask for held tickets, newest first, while a seat is free, and close the issues answered never; cards raised."""
    held = (
        Ticket.objects.exclude(state__in=Ticket.inactive_states())
        .exclude(extra__has_key=APPROVAL_KEY)
        .exclude(extra__has_key=NEVER_KEY)
        .order_by("-pk")
    )
    seats = cache(partial(_pass_seats, count=free_start_seats))
    # A card out for a ticket started without it, by an admin's message say, would hold back the next one.
    carded = [
        row.evidence.get(TICKET_KEY)
        for row in DeferredQuestion.owner_pending().filter(dedupe_marker__startswith=MARKER)
    ]
    for ticket in Ticket.objects.filter(pk__in=carded, extra__has_key=APPROVAL_KEY):
        _ask_or_report(ticket, seats=seats)
    for ticket in Ticket.objects.filter(pk__in=carded, state__in=Ticket.inactive_states()):
        _withdraw_pending(_rows(ticket), "the ticket is on hold or finished")
    before = pending_start_cards(forge_seat=True)
    for ticket in held.iterator():
        if spent():
            break
        if starts_without_approval(ticket):
            _withdraw_pending(_rows(ticket))
            continue
        if PlaceholderRow.holds(ticket.issue_url):
            _withdraw_pending(_rows(ticket), "a branch's placeholder row is never asked about")
            continue
        _ask_or_report(ticket, seats=seats)
    _clear_reports_of_tickets_that_need_no_card()
    raised = max(pending_start_cards(forge_seat=True) - before, 0)
    for ticket in Ticket.objects.filter(extra__has_key=NEVER_KEY, state=Ticket.State.IGNORED).order_by("pk"):
        if spent():
            break
        try:
            _close_refused_issue(ticket)
        except Exception:
            logger.exception("The issue of ticket %s answered never was not closed", ticket.pk)
    return raised


__all__ = [
    "MARKER",
    "NOT_NOW_KEY",
    "PREFIX",
    "RE_ASK_AFTER",
    "Verb",
    "add_finding",
    "apply_answer",
    "asked_a_day_ago",
    "continue_in_the_card_thread",
    "free_start_seats",
    "pending_start_cards",
    "start_or_ask",
    "sweep",
]
