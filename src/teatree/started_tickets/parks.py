"""An operational park: its internal card, and its one release once what it waited on is settled."""

import datetime as dt
import logging
from itertools import starmap
from typing import TYPE_CHECKING, NamedTuple, TypedDict

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from teatree.brief_fencing.untrusted_text import fence
from teatree.core.asking.ladder import ask
from teatree.core.modelkit.card_subject import CardSubject, SubjectKind
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import CardOption, QuestionCard
from teatree.core.models import Task, Ticket
from teatree.core.models.blocked_step import RECOVERY_MARKER_PREFIX, end_block, set_aside_cards
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.errors import InvalidTransitionError, NoPlanArtifactError
from teatree.core.models.owner_card_subject import ticket_subject
from teatree.started_tickets import handover, held_phase, infrastructure, push_job, stranded, waits
from teatree.started_tickets.admin_answer import affirmative, chosen_option
from teatree.started_tickets.push_job import RETRY_COOLDOWN
from teatree.ticket_intake.factory_instance import PARK_LABEL

if TYPE_CHECKING:
    from collections.abc import Callable

    from django.db.models import QuerySet

RECOVERY_KEY = "factory_operational_recovery"
#: The cause core hands over once it stopped retrying a run that kept being killed from outside.
INTERRUPTION = "interruption"
#: The causes that only say finished work is not on the forge: a published branch settles each of them.
PUSH_CAUSES = ("push", "remote", "checkout")
#: The causes a sweep reads the remote for: its own read of the remote already settles a remote cause.
READ_ON_EVERY_SWEEP = ("push", "checkout")
REPAIR_AGAIN = "Try three more repairs"
INVESTIGATE_FIRST = "Investigate first"
_REPAIRS_REFUSED = "Three repairs did not get this push past its checks: try three more, or investigate first?"
logger = logging.getLogger(__name__)


class RecoveryState(TypedDict, total=False):
    retries: int
    debugging: int
    after: str
    parked: bool
    failure: str
    task: int
    task_kind: str
    parked_at: str
    blocking_issue: str
    issue_read_at: str
    #: The checks refused the push, so its tries were repairs and its park asks an admin at once.
    checks_refused: bool


def states(ticket: Ticket) -> dict[str, RecoveryState]:
    return (ticket.extra or {}).get(RECOVERY_KEY) or {}


def park_marker(ticket_pk: int, cause: str) -> str:
    return f"{RECOVERY_MARKER_PREFIX}{ticket_pk}:{cause}"


def unpark(ticket: Ticket, reason: str) -> list[str]:
    """The one release of an operational park: every parked cause starts again with a fresh budget."""
    with transaction.atomic():
        locked = Ticket.objects.select_for_update().get(pk=ticket.pk)
        parked = [cause for cause, state in states(locked).items() if state.get("parked")]
        if not parked:
            return []
        labels = list((locked.extra or {}).get("labels") or [])
        locked.merge_extra(
            pop_keys=[(RECOVERY_KEY, cause) for cause in parked],
            set_keys={"labels": [label for label in labels if label != PARK_LABEL]} if PARK_LABEL in labels else None,
        )
        locked.append_context(f"Operational recovery released ({', '.join(parked)}): {reason}")
        markers = [park_marker(locked.pk, cause) for cause in parked]
        listed = set_aside_cards().filter(
            parked_task__ticket_id=locked.pk, dedupe_marker__startswith=RECOVERY_MARKER_PREFIX
        )
        recovery_cards = DeferredQuestion.objects.filter(
            Q(pk__in=DeferredQuestion.pending().filter(dedupe_marker__in=markers)) | Q(pk__in=listed)
        )
        end_block(recovery_cards, f"the park was released: {reason}", resolver_id="factory")
    ticket.extra, ticket.context = locked.extra, locked.context
    logger.info("who=factory ticket=%s unparked=%s why=%s", ticket.pk, ",".join(parked), reason)
    return parked


class _Release(NamedTuple):
    reason: str
    investigate: bool = False


def investigate(ticket: Ticket, cause: str, detail: str, *, asked_by_an_admin: bool = False) -> Task:
    """The one debugging run an operational failure is sent to: by recovery's own pass, or by an admin's answer."""
    lead = "An admin asked to investigate" if asked_by_an_admin else "Investigate"
    reason = f"{lead} operational failure ({cause}).\n{fence('recorded failure', detail)}"
    return handover.carry(ticket, lambda: ticket.schedule_implementing("debugging", reason=reason))


def release_settled(ticket: Ticket, *, healed: "Callable[[str, RecoveryState], bool]") -> None:
    """Keep every park's card open, then release the park once what it waited on is settled or each cause *healed*."""
    _keep_cards_open(ticket)
    release = _release(ticket, healed)
    if not release.reason:
        return
    failures = {
        cause: str(state.get("failure") or "") for cause, state in states(ticket).items() if state.get("parked")
    }
    unpark(ticket, release.reason)
    if release.investigate and failures:
        cause, detail = next(iter(failures.items()))
        try:
            investigate(ticket, cause, detail, asked_by_an_admin=True)
        except (NoPlanArtifactError, InvalidTransitionError):
            logger.info("who=factory ticket=%s no investigation could start now: recovery goes on alone", ticket.pk)


def _release(ticket: Ticket, healed: "Callable[[str, RecoveryState], bool]") -> _Release:
    parked = {cause: state for cause, state in states(ticket).items() if state.get("parked")}
    if not parked:
        return _Release("")
    if all(starmap(healed, parked.items())):
        return _Release(f"the {', '.join(sorted(parked))} failure healed")
    markers = tuple(park_marker(ticket.pk, cause) for cause in parked)
    cards = ticket_cards(ticket, markers)
    parked_at = {
        cause: at
        for cause, state in parked.items()
        if (at := _parked_at(state, cards.filter(dedupe_marker=park_marker(ticket.pk, cause))))
    }
    answered = Q(dedupe_marker__in=markers) | Q(audience=DeferredQuestion.Audience.ADMIN_QUESTION)
    admin = cards.filter(answered, answered_at__isnull=False)
    later = admin.filter(answered_at__gt=max(parked_at.values())).order_by("pk") if parked_at else admin.none()
    if card := next((card for card in later if affirmative(card)), None):
        chosen = chosen_option(card)
        return _Release(
            f"card #{card.pk} was answered by an admin after the park",
            chosen is not None and chosen.label == INVESTIGATE_FIRST,
        )
    for cause, state in parked.items():
        task = ticket.tasks.filter(pk=state.get("task")).first() if cause != INTERRUPTION else None
        if task is not None and infrastructure.killed_from_outside(task.attempts.effective().order_by("-pk").first()):
            return _Release(f"the {cause} park was charged to run {task.pk}, which was stopped from outside")
    if parked.keys() & set(PUSH_CAUSES) and published(ticket):
        return _Release("the forge now holds every commit of its branch")
    return _Release(_closed_issue_reason(ticket, parked, parked_at, cards))


def published(ticket: Ticket) -> bool:
    """Every checkout the ticket records reads as published, whoever pushed; one that cannot be read proves nothing."""
    if any(row.claims_a_path and row.checkout_unreadable for row in ticket.worktrees.all()):
        return False
    checkouts = stranded.checkouts_of(ticket)
    return bool(checkouts) and all(checkout.head and checkout.reading() is None for checkout in checkouts)


def settle_published(
    ticket: Ticket, refused: "push_job.PushJob | None" = None, *, causes: tuple[str, ...] = READ_ON_EVERY_SWEEP
) -> bool:
    """A push, remote or checkout cause, or a refused push job, ends once the ticket reads as published.

    Read outside any transaction, and only for a ticket that records such a job, or such a cause past its cooldown;
    the held phase is queued.
    """
    job = refused or _owed_refusal(ticket)
    recorded = {cause: state for cause, state in states(ticket).items() if cause in causes}
    due = job is not None or any(not _cooling(state) for state in recorded.values())
    if not due or not published(ticket):
        return False
    unpark(ticket, "the forge now holds every commit of its branch")
    with transaction.atomic():
        locked = Ticket.objects.select_for_update().get(pk=ticket.pk)
        if job is not None:
            push_job.mark_acted_on(locked, job.id)
        if spent := [cause for cause in PUSH_CAUSES if cause in states(locked)]:
            locked.merge_extra(pop_keys=[(RECOVERY_KEY, cause) for cause in spent])
    ticket.refresh_from_db()
    held_phase.release_held_phase(ticket, stranded.checkouts_of(ticket))
    return True


def _cooling(state: RecoveryState) -> bool:
    return bool(after := state.get("after")) and dt.datetime.fromisoformat(after) > timezone.now()


def _owed_refusal(ticket: Ticket) -> "push_job.PushJob | None":
    job = push_job.PushJob.latest(ticket.pk)
    return job if job is not None and not job.landed and job.owes_outcome(ticket) else None


def _parked_at(state: RecoveryState, park_cards: "QuerySet[DeferredQuestion]") -> dt.datetime | None:
    if at := state.get("parked_at"):
        return dt.datetime.fromisoformat(at)
    card = park_cards.order_by("-created_at").first()
    return card.created_at if card is not None else None


def ticket_cards(ticket: Ticket, markers: tuple[str, ...] = ()) -> "QuerySet[DeferredQuestion]":
    return DeferredQuestion.objects.filter(
        Q(parked_task__ticket_id=ticket.pk) | Q(task_session__ticket_id=ticket.pk) | Q(dedupe_marker__in=markers)
    )


def _closed_issue_reason(
    ticket: Ticket,
    parked: dict[str, RecoveryState],
    parked_at: dict[str, dt.datetime],
    cards: "QuerySet[DeferredQuestion]",
) -> str:
    """The issue the park waits on closed after it; read once per cause and cooldown."""
    now = timezone.now()
    for cause, state in parked.items():
        since, read_at = parked_at.get(cause), state.get("issue_read_at")
        if since is None or (read_at and now < dt.datetime.fromisoformat(read_at) + RETRY_COOLDOWN):
            continue
        if not DeferredQuestion.pending().filter(dedupe_marker=park_marker(ticket.pk, cause)).exists():
            continue
        if not (url := state.get("blocking_issue") or blocking_issue(ticket, cards.filter(created_at__lte=since))):
            continue
        ticket.merge_extra(merge_into_dicts={RECOVERY_KEY: {cause: {**state, "issue_read_at": now.isoformat()}}})
        if waits.issue_closed_after(ticket, url, since):
            return f"the issue its {cause} park waited on is closed: {url}"
    return ""


def blocking_issue(ticket: Ticket, cards: "QuerySet[DeferredQuestion]") -> str:
    """The newest other issue a card of the ticket asked about, whichever link ties the card to it."""
    for card in cards.order_by("-created_at", "-pk"):
        about = CardSubject.from_evidence((card.evidence or {}).get("about"))
        if about is not None and about.kind is SubjectKind.ISSUE and about.url not in {"", ticket.issue_url}:
            return about.url
    return ""


def _keep_cards_open(ticket: Ticket) -> None:
    """A park whose card was closed gets its internal card again, dated by the park, so it stays visible."""
    if ticket.state in Ticket.merged_states():
        return
    for cause, state in states(ticket).items():
        marker = park_marker(ticket.pk, cause)
        if not state.get("parked") or DeferredQuestion.pending().filter(dedupe_marker=marker).exists():
            continue
        if _answered_by_an_admin(marker, state):
            continue
        if "parked_at" not in state and (
            at := _parked_at(state, DeferredQuestion.objects.filter(dedupe_marker=marker))
        ):
            ticket.merge_extra(merge_into_dicts={RECOVERY_KEY: {cause: {**state, "parked_at": at.isoformat()}}})
        # no parked task: the drain closes a card whose ticket's merge requests settled, and the park outlives that
        record_park_card(ticket, cause, str(state.get("failure") or ""), state, parked_task=None)


def _answered_by_an_admin(marker: str, state: RecoveryState) -> bool:
    """An admin answered the park's card since the park: the answer stands, and no new card asks it again."""
    by_hand = DeferredQuestion.OWNER_CHANNELS - {DeferredQuestion.ResolvedVia.POLICY}
    answered = DeferredQuestion.objects.filter(
        dedupe_marker=marker, answered_at__isnull=False, resolved_via__in=by_hand
    )
    if at := state.get("parked_at"):
        answered = answered.filter(answered_at__gte=dt.datetime.fromisoformat(at))
    return answered.exists()


def _repairs_refused_card(ticket: Ticket, detail: str) -> QuestionCard:
    return QuestionCard(
        decision=AdminDecision.ARCHITECTURE,
        checked=("The commits are safe in the checkout, and nothing was pushed.",),
        blocker="Three repairs were made, and the checks refused the push after each of them.",
        why="The factory never pushes work its checks refuse.",
        options=(
            CardOption(
                REPAIR_AGAIN, "I repair it and run the checks before each push, up to three times.", recommended=True
            ),
            CardOption(
                INVESTIGATE_FIRST, "A debugging run finds why the checks refuse the push, and the work goes on from it."
            ),
        ),
        about=ticket_subject(ticket),
    ).with_quote(_REPAIRS_REFUSED, detail)


def record_park_card(ticket: Ticket, cause: str, detail: str, state: RecoveryState, *, parked_task: Task | None) -> str:
    """The park's one card: an admin's at once after three refused repairs of a push, else internal and listed."""
    note = (
        f"Operational recovery exhausted ({cause}): {state.get('retries', 0)} retries and "
        f"{state.get('debugging', 0)} debugging attempts. Ticket parked.\n{detail}"
    )
    marker = park_marker(ticket.pk, cause)
    if state.get("checks_refused"):
        ask(_REPAIRS_REFUSED, card=_repairs_refused_card(ticket, detail), marker=marker, parked_task=parked_task)
        return note
    DeferredQuestion.record(
        note,
        dedupe_marker=marker,
        parked_task=parked_task,
        evidence={"operational_cause": cause, "ticket": ticket.pk, "failure": detail},
    )
    return note
