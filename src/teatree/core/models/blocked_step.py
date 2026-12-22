"""The one call a blocked step makes: an admin's earlier order, one card with the ticket set aside, or one more try.

A step that cannot go on (a decision it may not take, an access it lacks, a request it can read two ways, the same
failure again) calls :func:`blocked` and does what the verdict says. It never queues another round, retries or falls
back on its own. Setting a ticket aside is allowed only through this call, which gives it an owner (the admins), a card
raised at once that says what blocks it, a request to save its work on the forge (``KEEP_CHECKOUT_WORK``) and a place on
the blocked-work list the admins are chased with (``blocked_work``), which says whether that work is saved.
"""

import hashlib
import importlib
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from functools import partial
from typing import TYPE_CHECKING, Final

from django.apps import apps
from django.db import transaction
from django.db.models import Exists, Max, OuterRef, Q, QuerySet
from django.utils import timezone

from teatree.core.modelkit.gate_registry import KEEP_CHECKOUT_WORK, get_resolver
from teatree.core.modelkit.owner_decision import AdminDecision, admin_kept_decision
from teatree.core.modelkit.phases import CARD_SERVING_PHASES
from teatree.core.modelkit.question_card import CardOption, QuestionCard
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.errors import TaskMintRefusedError
from teatree.core.models.ticket import Ticket

if TYPE_CHECKING:
    from teatree.core.models.task import Task

#: How many times the same step may fail the same way before it asks instead of trying again.
REPEAT_LIMIT: Final = 2
MARKER_PREFIX: Final = "blocked:"
#: The card operational recovery leaves when it gives up on a cause: a ticket set aside the same way, on the same list.
RECOVERY_MARKER_PREFIX: Final = "factory-recovery:"
_FACTORY_STEP: Final = 0
_KEY_DIGEST_CHARS: Final = 12


class BlockedCause(StrEnum):
    NEEDS_DECISION = "decision"
    MISSING_CAPABILITY = "capability"
    AMBIGUOUS_REQUIREMENT = "requirement"
    REPEATED_FAILURE = "repeat"
    GUARD_DECISION = "guard"


_DECISION: Final = {
    BlockedCause.NEEDS_DECISION: AdminDecision.PRODUCT_SCOPE,
    BlockedCause.MISSING_CAPABILITY: AdminDecision.CREDENTIALS,
    BlockedCause.AMBIGUOUS_REQUIREMENT: AdminDecision.PRODUCT_SCOPE,
    BlockedCause.REPEATED_FAILURE: AdminDecision.ARCHITECTURE,
    BlockedCause.GUARD_DECISION: AdminDecision.IRREVERSIBLE,
}
_WHY: Final = {
    BlockedCause.NEEDS_DECISION: "The factory cannot settle this from what it found, and a guess costs more rounds.",
    BlockedCause.MISSING_CAPABILITY: "The factory lacks what this step needs and does not work around it.",
    BlockedCause.AMBIGUOUS_REQUIREMENT: "The request reads in more than one way, and the wrong reading wastes work.",
    BlockedCause.REPEATED_FAILURE: "The same step failed the same way again, so another try would only repeat it.",
    BlockedCause.GUARD_DECISION: "A check blocks the change, and only an admin may say the check is wrong.",
}
#: What ends each kind of block, as the blocked-work list words it.
UNBLOCKS: Final = {
    BlockedCause.NEEDS_DECISION: "an admin answers",
    BlockedCause.MISSING_CAPABILITY: "the access is given",
    BlockedCause.AMBIGUOUS_REQUIREMENT: "an admin names one reading",
    BlockedCause.REPEATED_FAILURE: "an admin picks a new approach",
    BlockedCause.GUARD_DECISION: "an admin judges the finding",
}
_FACTORY_WAITS: Final = "Until an admin answers, the factory leaves this step undone and uses no other way around it."


def _digest_of(overlay: str, subject: str, *parts: str) -> str:
    named = "\n".join((overlay, " ".join(subject.casefold().split()), *parts))
    return hashlib.sha256(named.encode()).hexdigest()[:_KEY_DIGEST_CHARS]


@dataclass(frozen=True, slots=True)
class BlockKey:
    """What identifies one block: the one definition of its cards' markers, so a reader finds the card it asked."""

    ticket_pk: int
    cause: BlockedCause
    overlay: str
    subject: str
    facts: str = ""

    @property
    def scope(self) -> str:
        """The marker prefix of every card of this block under the same facts, whichever instance raised it."""
        return f"{MARKER_PREFIX}{self.ticket_pk}:{self.cause}:{_digest_of(self.overlay, self.subject, self.facts)}:"

    def marker(self, occurrence: str = "") -> str:
        return f"{self.scope}{_digest_of(self.overlay, self.subject, occurrence)}"

    def markers(self, occurrence: str = "") -> list[str]:
        """The markers a card of this block may carry: one raised before facts joined the key has no scope in it."""
        earlier = f"{MARKER_PREFIX}{self.ticket_pk}:{self.cause}:{_digest_of(self.overlay, self.subject, occurrence)}"
        return [self.marker(occurrence), *([] if self.facts else [earlier])]


@dataclass(frozen=True, slots=True)
class BlockedStep:
    """What is blocked, why, and what was checked; *task* is the step whose ticket parks, ``None`` for a factory step.

    *subject* names the blocker in a few plain words and, with *cause*, is the whole identity of the question: two
    reports that word *stuck* or *checked* differently are still one question, and an earlier answer is reused only
    on the same ticket (for a factory step, inside the overlay *overlay* names). *facts* are what makes the question a
    different one when they change (the value a login refused): the same facts raise no second card while one is open,
    and changed facts raise one. *occurrence* tells one instance of the block from the next (the task that hit it, a
    day): each is asked once, ever, so a replay asks nothing. *occurrences* counts a repeated failure, read by the
    caller from its own durable rows.
    """

    cause: BlockedCause
    subject: str
    ask: str
    stuck: str
    checked: tuple[str, ...]
    options: tuple[CardOption, ...] = ()
    links: tuple[tuple[str, str], ...] = ()
    task: "Task | None" = None
    overlay: str = ""
    facts: str = ""
    occurrence: str = ""
    occurrences: int = REPEAT_LIMIT

    @property
    def overlay_name(self) -> str:
        return self.task.ticket.overlay if self.task is not None else self.overlay

    @property
    def _ticket_pk(self) -> int:
        return self.task.ticket_id if self.task is not None else _FACTORY_STEP

    @property
    def kind(self) -> str:
        """The decision this step asks for on its ticket: what an admin's earlier answer is matched on."""
        return f"{MARKER_PREFIX}{self._ticket_pk}:{self.cause}:{_digest_of(self.overlay_name, self.subject)}"

    @property
    def key(self) -> BlockKey:
        return BlockKey(self._ticket_pk, self.cause, self.overlay_name, self.subject, self.facts)

    @property
    def marker(self) -> str:
        return self.key.marker(self.occurrence)

    def _silence(self) -> str:
        if self.task is None:
            return _FACTORY_WAITS
        listed = "" if admin_kept_decision(_DECISION[self.cause]) else "keep this ticket on your blocked-work list and "
        return f"I {listed}bump this card until {UNBLOCKS[self.cause]}."

    def card(self) -> QuestionCard:
        from teatree.core.modelkit.card_subject import CardSubject

        return QuestionCard(
            decision=_DECISION[self.cause],
            checked=self.checked,
            blocker=self.stuck,
            why=_WHY[self.cause],
            options=self.options,
            links=self.links,
            repeat_key=self.kind,
            material=(("blocker", self.subject),),
            about=None if self.task is not None else CardSubject.factory(self.subject),
            if_unanswered=self._silence(),
        )


@dataclass(frozen=True, slots=True)
class Ordered:
    """An admin already decided this block or this kind of block; the blocked task was resumed with *answer*."""

    answer: str


@dataclass(frozen=True, slots=True)
class Parked:
    """The question is with the admins and the ticket is parked; *raised* is false when it was asked before."""

    question: DeferredQuestion
    raised: bool


@dataclass(frozen=True, slots=True)
class Retry:
    """The failure has not repeated often enough to ask: the step may try once more."""

    occurrences: int


type Verdict = Ordered | Parked | Retry


def blocked(
    step: BlockedStep, *, refresh_unmirrored: Callable[[DeferredQuestion, DeferredQuestion], bool] | None = None
) -> Verdict:
    """Ask once per cause and subject, park the ticket, and hand back an admin's earlier answer when there is one."""
    if step.cause is BlockedCause.REPEATED_FAILURE and step.occurrences < REPEAT_LIMIT:
        return Retry(step.occurrences)
    ladder = importlib.import_module("teatree.core.asking.ladder")
    with transaction.atomic():
        stored = step.key.markers(step.occurrence)
        asked = DeferredQuestion.objects.select_for_update().filter(
            Q(dedupe_marker__startswith=step.key.scope) | Q(dedupe_marker__in=stored)
        )
        if (pending := asked.filter(answered_at__isnull=True, dismissed_at__isnull=True).first()) is not None:
            if refresh_unmirrored:
                pending = ladder.ask(
                    step.ask,
                    card=step.card(),
                    marker=pending.dedupe_marker,
                    parked_task=step.task,
                    task_session=step.task.session if step.task is not None else None,
                    refresh_unmirrored=refresh_unmirrored,
                ).row
            return Parked(pending, raised=False)
        question = ladder.ask(
            step.ask,
            card=step.card(),
            marker=asked.filter(dedupe_marker__in=stored).values_list("dedupe_marker", flat=True).first()
            or step.marker,
            parked_task=step.task,
            task_session=step.task.session if step.task is not None else None,
        ).row
    if question.answered_at is not None:
        return Ordered(question.answer_text)
    if step.task is not None and question.is_pending:
        # Landing reads the checkout's git, so it waits for the write window the card was raised in to close.
        transaction.on_commit(partial(request_landing, step.task), robust=True)
    return Parked(question, raised=question.is_pending)


def request_landing(task: "Task") -> bool:
    """Ask the overlay to push *task*'s checkout work to the forge; ``True`` when queued."""
    return bool(get_resolver(KEEP_CHECKOUT_WORK)(task, attempt=None))


type StepInTurn = Callable[[str, DeferredQuestion | None], BlockedStep]


def asked_in_turn(step_for: StepInTurn) -> list[DeferredQuestion]:
    """The cards of one question, newest first: the first card, then each one asked after an earlier one settled."""
    cards: list[DeferredQuestion] = []
    occurrence = ""
    while (
        card := DeferredQuestion.objects.filter(
            dedupe_marker__in=step_for(occurrence, None).key.markers(occurrence)
        ).first()
    ) is not None:
        cards.append(card)
        occurrence = f"after-{card.pk}"
    return cards[::-1]


def ask_in_turn(
    step_for: StepInTurn,
    *,
    cooldown: timedelta | None,
    refresh_unmirrored: Callable[[DeferredQuestion, DeferredQuestion], bool] | None = None,
) -> None:
    """Ask once; a card answered or dismissed with the step still blocked is asked again once *cooldown* passed."""
    cards = asked_in_turn(step_for)
    newest = next(iter(cards), None)
    if newest is None:
        blocked(step_for("", None))
        return
    if newest.is_pending and refresh_unmirrored:
        previous = cards[1] if len(cards) > 1 else None
        blocked(step_for(f"after-{previous.pk}" if previous else "", previous), refresh_unmirrored=refresh_unmirrored)
        return
    settled_at = newest.answered_at or newest.dismissed_at
    if cooldown is not None and settled_at is not None and timezone.now() >= settled_at + cooldown:
        blocked(step_for(f"after-{newest.pk}", newest))


def set_aside_cards() -> QuerySet[DeferredQuestion]:
    """Every ticket a card sets aside, a blocked step's or operational recovery's: the one predicate.

    A pending card counts. So does a ticket's newest card once it was closed without an answer, whoever closed it (an
    admin, the age ceiling, a drain resolver that read the ticket's pull requests as settled): closing a card proves
    nothing about the block, so the ticket stays on the list the admins are chased with until a later task runs, the
    ticket finishes or :func:`end_block` releases the card's marker.
    """
    marker = Q(dedupe_marker__startswith=MARKER_PREFIX) | Q(dedupe_marker__startswith=RECOVERY_MARKER_PREFIX)
    family = DeferredQuestion.objects.filter(marker, parked_task__isnull=False)
    newest = family.values("parked_task__ticket_id").annotate(newest=Max("pk")).values("newest")
    ran_since = (
        apps.get_model("core", "Task")
        .objects.filter(ticket_id=OuterRef("parked_task__ticket_id"), created_at__gt=OuterRef("created_at"))
        .exclude(phase__in=CARD_SERVING_PHASES)
    )
    closed = Q(pk__in=newest, dismissed_at__isnull=False) & ~Exists(ran_since)
    return family.filter(Q(dismissed_at__isnull=True) | closed, answered_at__isnull=True).exclude(
        parked_task__ticket__state__in=Ticket.finished_states()
    )


def end_block(cards: Iterable[DeferredQuestion], reason: str, *, resolver_id: str) -> None:
    """The block these *cards* hold is over: pending ones are dismissed and none counts as set aside any more."""
    ended = list(cards)
    for card in ended:
        card.mark_stale(reason, resolver_id=resolver_id)
    DeferredQuestion.objects.filter(pk__in=[card.pk for card in ended]).release_markers()


def parked_question(ticket: Ticket) -> DeferredQuestion | None:
    pending = set_aside_cards().filter(dismissed_at__isnull=True)
    return pending.filter(dedupe_marker__startswith=f"{MARKER_PREFIX}{ticket.pk}:").first()


def refuse_parked_mint(ticket: Ticket, *, phase: str) -> None:
    """No task starts on a ticket whose blocked step waits for an admin; a task serving a card is exempt."""
    if phase not in CARD_SERVING_PHASES and (question := parked_question(ticket)) is not None:
        message = f"ticket {ticket.pk} waits for an admin's answer to question {question.pk}; no task starts before it"
        raise TaskMintRefusedError(message)
