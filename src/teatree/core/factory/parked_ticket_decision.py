"""The blocked-work chase: one card listing every blocked ticket, answered by retiring them or trying them again."""

import hashlib
import logging
from collections import Counter
from collections.abc import Mapping

from django.db import transaction
from django.db.models import Q, QuerySet
from django.utils import timezone

from teatree.core.answering.question_coordinator import Delegation, settle_as_agent
from teatree.core.answering.standing_order import PARKED_MARKER_PREFIX
from teatree.core.factory.health_signal import HealthSignal, SignalCollection
from teatree.core.factory.parked_tickets import (
    TaskPair,
    aged_parked_tasks,
    investigate_parked_review,
    still_parked,
    task_pair,
    unclassified_failure,
)
from teatree.core.intake.ticket_assessment import Assessment, Recommendation, assessment_before_asking
from teatree.core.modelkit.answer_text import answered_with
from teatree.core.modelkit.card_subject import CardSubject
from teatree.core.modelkit.gate_registry import INVESTIGATE_PARK, UNPARK_TICKET, get_resolver
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.phases import normalize_phase
from teatree.core.modelkit.question_card import MAX_CHECKED_FACTS, CardOption, QuestionCard
from teatree.core.modelkit.ticket_card_title import safe_ticket_card_title
from teatree.core.models import Task, Ticket
from teatree.core.models.blocked_step import MARKER_PREFIX, RECOVERY_MARKER_PREFIX, end_block, set_aside_cards
from teatree.core.models.blocked_work import (
    CHASE_AFTER,
    blocked_work,
    note_refusal,
    reopen,
    request_missing_landings,
    retire_may_proceed,
)
from teatree.core.models.deferred_question import DeferredQuestion, DeferredQuestionError
from teatree.core.models.errors import InvalidTransitionError, NoPlanArtifactError, TaskMintRefusedError
from teatree.core.models.known_issue import KnownIssue
from teatree.core.models.owner_card_recording import OVERLAY_KEY
from teatree.core.models.question_actions import delegated_refusal
from teatree.core.question_heal import refresh_checked_facts
from teatree.core.worktree.unshipped_work import escalate_unshipped_work_once, unshipped_work_paths

PARKED_DECISION_KIND = "parked-tickets"
RETIRE_ANSWER = "Retire them"
TRY_AGAIN_ANSWER = "Try them again"
TRY_AGAIN_WORDS = "Try again with a changed approach: read what blocks it first, then take a different step."
_INVESTIGATE = "Investigate why the newest task stopped, then continue the work with a changed approach"
INVESTIGATE_REASON = f"{_INVESTIGATE}; an admin chose Try them again on the blocked-work list."
# Most specific first: a plan refusal is a mint refusal, which is a transition refusal.
_REFUSED_AS: dict[type[Exception], str] = {
    NoPlanArtifactError: "no plan is recorded",
    TaskMintRefusedError: "a new task is refused",
    InvalidTransitionError: "its state allows no new task",
}
_REFUSALS = tuple(_REFUSED_AS)
_NOT_STARTED = "no task was started"
_QUESTION = "Should I retire the blocked tickets, or try them again with a changed approach?"
_QUOTED_TITLES = 3
logger = logging.getLogger(__name__)


def _tickets_have(count: int) -> str:
    return "1 ticket has" if count == 1 else f"{count} tickets have"


def listed_tasks() -> list[Task]:
    """Every blocked ticket's task: aged failed newest tasks, and the task of each newest unanswered set-aside card.

    A card only the admin may settle is listed too: the list is the one chase, so a dismissed one is not forgotten.
    """
    listed = {task.pk: task for task in aged_parked_tasks()}
    listed.update({item.task.pk: item.task for item in blocked_work()})
    return sorted(listed.values(), key=lambda task: task.pk)


def awaiting_decision(tasks: list[Task]) -> list[Task]:
    ruled = _ordered_pairs()
    return [task for task in tasks if task_pair(task) not in ruled]


def _ordered_pairs() -> set[TaskPair]:
    ordered = DeferredQuestion.objects.settled_by_order().filter(dedupe_marker__contains=PARKED_MARKER_PREFIX)
    return {pair for question in ordered for pair in _card_pairs(question)}


def parked_ticket_signals() -> SignalCollection:
    count = len(awaiting_decision(listed_tasks()))
    if not count:
        return SignalCollection()
    return SignalCollection(
        (
            HealthSignal(
                fingerprint="parked-tickets-await-owner",
                severity=KnownIssue.Severity.WARNING,
                kind="parked_tickets",
                summary=(
                    f"{_tickets_have(count)} set aside by a blocked step or a failed newest task over 14 days old"
                    " — the owner is chased until each is fixed or retired"
                ),
            ),
        )
    )


def _listed_pairs(tasks: list[Task]) -> list[list[int]]:
    return [list(task_pair(task)) for task in tasks]


def parked_marker(tasks: list[Task]) -> str:
    return f"{PARKED_MARKER_PREFIX}{hashlib.sha256(repr(_listed_pairs(tasks)).encode()).hexdigest()[:40]}"


def _quoted_titles(tasks: list[Task]) -> str:
    titles = [
        title
        for task in tasks
        if (title := safe_ticket_card_title(task.ticket.card_description, task.ticket.extra, ""))
    ]
    shown = "; ".join(titles[:_QUOTED_TITLES])
    return f"{shown}; and {len(titles) - _QUOTED_TITLES} more" if len(titles) > _QUOTED_TITLES else shown


def _shown_card_pending() -> bool:
    return (
        DeferredQuestion.owner_pending()
        .filter(dedupe_marker__startswith=PARKED_MARKER_PREFIX)
        .exclude(slack_ts="")
        .exists()
    )


def _listed_lines(tasks: list[Task], advice: Mapping[int, str]) -> tuple[str, ...]:
    """One line per blocked ticket of *tasks* with its check's advice, as many as the card has room for."""
    pks = {task.pk for task in tasks}
    blocked = [item for item in blocked_work() if item.task.pk in pks]
    request_missing_landings(blocked)
    room = MAX_CHECKED_FACTS - 2
    shown = [f"{item.line().rstrip('.')}; {advice.get(item.task.ticket_id, 'not checked')}." for item in blocked[:room]]
    return (
        (*shown[: room - 1], f"And {len(blocked) - room + 1} more blocked tickets.")
        if len(blocked) > room
        else tuple(shown)
    )


def _refusal_text(tasks: list[Task]) -> str:
    pks = {task.pk for task in tasks}
    refused = Counter(item.refused for item in blocked_work() if item.task.pk in pks and item.refused)
    if not refused:
        return ""
    return "; a fresh start was refused: " + ", ".join(f"{why} for {count}" for why, count in refused.most_common(3))


def _checked(tasks: list[Task]) -> list[Assessment] | None:
    """Each listed ticket's check before asking, or ``None`` while one still runs."""
    found: list[Assessment] = []
    for ticket in {task.ticket_id: task.ticket for task in tasks}.values():
        if (assessment := assessment_before_asking(ticket)) is None:
            return None
        found.append(assessment)
    return found


def ask_owner_about_parked(tasks: list[Task]) -> DeferredQuestion | None:
    if not tasks or _shown_card_pending() or (assessments := _checked(tasks)) is None:
        return None
    advice = {found.facts["ticket"]["id"]: found.short() for found in assessments}
    all_done = all(found.recommendation is Recommendation.CLOSE_AS_DONE for found in assessments)
    causes = Counter((task.failure_kind or "blocked step").replace("_", " ") for task in tasks)
    cause_text = ", ".join(f"{count} {cause}" for cause, count in causes.most_common(3)) + _refusal_text(tasks)
    card = QuestionCard(
        decision=AdminDecision.IRREVERSIBLE,
        checked=(
            f"{_tickets_have(len(tasks))} been set aside.",
            f"Recorded causes include {cause_text}.",
            *_listed_lines(tasks, advice),
        ),
        blocker="Each ticket waits for you or for its cause to be fixed; none is forgotten.",
        why="I ask you again in this thread until each ticket is unblocked or retired by you.",
        options=(
            CardOption(
                TRY_AGAIN_ANSWER,
                "I give each ticket a fresh start: answer its card, release its park or start an investigation; "
                "a card only you may settle is raised again.",
                recommended=not all_done,
            ),
            CardOption(
                RETIRE_ANSWER,
                "I save the work on the forge, close these work records and queue the removal of their checkouts.",
                recommended=all_done,
            ),
        ),
        about=CardSubject.factory("The tickets set aside"),
        repeat_key=PARKED_DECISION_KIND,
    ).with_quote(_QUESTION, _quoted_titles(tasks))
    try:
        return DeferredQuestion.record(
            _QUESTION,
            dedupe_marker=parked_marker(tasks),
            card=card,
            refresh_unmirrored=refresh_checked_facts,
            private_context={"task_pairs": _listed_pairs(tasks), **_single_overlay(tasks)},
        )
    except DeferredQuestionError:
        logger.exception("parked-ticket owner card refused")
        return None


def _single_overlay(tasks: list[Task]) -> dict[str, str]:
    overlays = {task.ticket.overlay for task in tasks}
    return {OVERLAY_KEY: overlays.pop() if len(overlays) == 1 else ""}


def _decided(answer: str) -> QuerySet[DeferredQuestion]:
    """List cards an admin answered with *answer* in person, or, for a fresh start, by an order in their own words."""
    decided = DeferredQuestion.answered_by_admin([answer])
    if answer == TRY_AGAIN_ANSWER:
        decided |= DeferredQuestion.objects.settled_by_order().filter(answered_with([answer]))
    return decided.filter(dedupe_marker__contains=PARKED_MARKER_PREFIX)


def _owner_answers(answer: str) -> QuerySet[DeferredQuestion]:
    return _decided(answer).filter(dedupe_marker__startswith=PARKED_MARKER_PREFIX)


def still_to_ask(tasks: list[Task]) -> list[Task]:
    """*tasks* whose ticket no "Try them again" answer listed within the chase interval: an answer stands a day."""
    since = timezone.now() - CHASE_AFTER
    held = {
        ticket_id
        for question in _decided(TRY_AGAIN_ANSWER).filter(answered_at__gte=since)
        for ticket_id, _ in _card_pairs(question)
    }
    return [task for task in tasks if task.ticket_id not in held]


def _card_pairs(question: DeferredQuestion) -> set[TaskPair]:
    listed = question.evidence.get("private_context", {}).get("task_pairs", [])
    return {(ticket_id, task_id) for ticket_id, task_id in listed}


def release_undecided_answers() -> None:
    """Ask again after a non-decision: a stray answer, an age-ceiling retirement, or a card a day old without effect."""
    cards = DeferredQuestion.objects.filter(dedupe_marker__startswith=PARKED_MARKER_PREFIX)
    cards.release_undecided((RETIRE_ANSWER, TRY_AGAIN_ANSWER))
    cut = timezone.now() - CHASE_AFTER
    chased = Q(dismissed_at__lt=cut) | (answered_with([TRY_AGAIN_ANSWER]) & Q(answered_at__lt=cut))
    cards.filter(chased).release_markers()


def _retiring_pairs() -> set[TaskPair]:
    return {pair for answer in _owner_answers(RETIRE_ANSWER) for pair in _card_pairs(answer)}


@transaction.atomic(savepoint=False)
def _may_restart(task: Task) -> bool:
    """Serialize a mint with any reply to the list, after the forge read and inside the ticket lock."""
    pending = (
        DeferredQuestion.owner_pending()
        .select_for_update()
        .filter(
            dedupe_marker__startswith=PARKED_MARKER_PREFIX,
            evidence__private_context__task_pairs__contains=_listed_pairs([task]),
        )
    )
    list(pending.values_list("pk", flat=True))
    return task_pair(task) not in _retiring_pairs()


def chase_parked_tasks(listed: list[Task]) -> None:
    retiring = _retiring_pairs()
    live = {task_pair(task) for task in listed}
    remaining = []
    for task in awaiting_decision(listed):
        if task_pair(task) in retiring:
            continue
        if investigate_parked_review(task, _may_restart) or _investigate_unclassified_halt(task):
            if not _still_set_aside(task):
                live.discard(task_pair(task))
        else:
            remaining.append(task)
    asked = still_to_ask(remaining)
    _settle_changed_parked_cards(asked, live)
    ask_owner_about_parked(asked)


def _settle_changed_parked_cards(awaiting: list[Task], live: set[TaskPair]) -> None:
    """Keep a delivered card answerable while any of its exact tasks is still parked."""
    current = parked_marker(awaiting) if awaiting else ""
    changed = (
        DeferredQuestion.owner_pending()
        .filter(dedupe_marker__startswith=PARKED_MARKER_PREFIX)
        .exclude(dedupe_marker=current)
    )
    stale = []
    for question in changed:
        pairs = _card_pairs(question)
        if question.slack_ts and (not pairs or not pairs.isdisjoint(live)):
            continue
        if question.mark_stale("the parked tickets changed", resolver_id="parked_tickets_changed"):
            stale.append(question.pk)
    DeferredQuestion.objects.filter(pk__in=stale).release_markers()


def _still_set_aside(task: Task) -> bool:
    ticket = Ticket.objects.get(pk=task.ticket_id)
    return still_parked(ticket, task.pk) or set_aside_cards().filter(parked_task_id=task.pk).exists()


def apply_retire_answers(listed: list[Task]) -> int:
    """Retire the tickets each "Retire them" answer listed, once their work is on the forge, and count them.

    An answer stays open while a ticket it listed waits for its saved copy; a spent answer frees its marker, which
    also keeps it from being applied twice.
    """
    retired = 0
    spent: list[DeferredQuestion] = []
    for question in _owner_answers(RETIRE_ANSWER):
        ticket_ids, waiting = _retire_parked(_card_pairs(question), listed)
        if ticket_ids:
            logger.info("parked-tickets: owner answer %s retired tickets %s", question.pk, ticket_ids)
        retired += len(ticket_ids)
        if not waiting:
            spent.append(question)
    DeferredQuestion.objects.filter(pk__in=[question.pk for question in spent]).release_markers()
    return retired


def apply_try_again_answers() -> int:
    """Give every ticket a "Try them again" answer listed a fresh start, and count the ones that got it.

    An answer that started nothing stays open until the chase frees it, so the same card is not raised again at once.
    A card only an admin may settle is raised again for them, one per pass, so the tap never fans out into a card each.
    """
    started = 0
    reopened: list[DeferredQuestion] = []
    spent: list[DeferredQuestion] = []
    for question in _owner_answers(TRY_AGAIN_ANSWER):
        pairs = _card_pairs(question)
        tasks = [task for task in Task.objects.filter(pk__in=[pk for _, pk in pairs]) if _still_set_aside(task)]
        done = sum(_try_again(task, reopened) for task in tasks)
        started += done
        if done or not tasks:
            spent.append(question)
    DeferredQuestion.objects.filter(pk__in=[question.pk for question in spent]).release_markers()
    return started


@transaction.atomic
def _try_again(task: Task, reopened: list[DeferredQuestion]) -> bool:
    ticket = Ticket.objects.select_for_update().get(pk=task.ticket_id)
    cards = list(set_aside_cards().filter(parked_task__ticket_id=ticket.pk))
    if any(card.parked_task_id != task.pk for card in cards) or (not cards and not still_parked(ticket, task.pk)):
        return False
    gone = [card for card in cards if card.dismissed_at is not None and card.dedupe_marker.startswith(MARKER_PREFIX)]
    admin_only = [card for card in gone if delegated_refusal(card) is not None]
    results = [_fresh_start(card, ticket) for card in cards if card not in gone]
    if admin_only and not reopened and (fresh := reopen(admin_only[0])) is not None:
        reopened.append(fresh)
        results.append(True)
    closed = [card for card in gone if card not in admin_only]
    if closed or not cards:
        refused = _investigate(ticket)
        if refused:
            note_refusal(closed, refused)
        else:
            end_block(
                closed, "an admin chose Try them again on the blocked-work list", resolver_id="blocked_work_retry"
            )
        results.append(not refused)
    return any(results)


def _fresh_start(card: DeferredQuestion, ticket: Ticket) -> bool:
    if card.dedupe_marker.startswith(RECOVERY_MARKER_PREFIX):
        return bool(get_resolver(UNPARK_TICKET)(ticket, "an admin chose Try them again on the blocked-work list"))
    delegation = Delegation(
        actor="blocked-work list",
        rule="An admin chose Try them again on the blocked-work list",
        evidence={"ticket": ticket.pk},
    )
    try:
        resolved = settle_as_agent(card, TRY_AGAIN_WORDS, delegation)
    except DeferredQuestionError:
        logger.info("blocked-work list: card %s needs an admin's own answer, so it keeps it", card.pk)
        return False
    except _REFUSALS as refusal:
        note_refusal([card], _refusal_words(refusal))
        return False
    if resolved is None:
        return False
    if (
        resolved.parked_task is not None
        and resolved.parked_task.child_tasks.filter(status__in=Task.Status.active()).exists()
    ):
        return True
    note_refusal([reopen(resolved) or resolved], _NOT_STARTED)
    return False


def _refusal_words(refusal: Exception) -> str:
    return next(words for kind, words in _REFUSED_AS.items() if isinstance(refusal, kind))


def _unexplained_author_stop(task: Task) -> bool:
    return (
        task.ticket.role == Ticket.Role.AUTHOR
        and normalize_phase(task.phase) not in {"debugging", "planning"}
        and not task.execution_reason.startswith(_INVESTIGATE)
        and unclassified_failure(task)
    )


def _investigate_unclassified_halt(task: Task) -> bool:
    """An unexplained author halt gets one investigation before the list asks about it."""
    if not _unexplained_author_stop(task):
        return False
    try:
        return bool(get_resolver(INVESTIGATE_PARK)(task, f"{_INVESTIGATE}.", _still_investigable))
    except _REFUSALS:
        return False


def _still_investigable(ticket: Ticket, task: Task) -> bool:
    if ticket.role != Ticket.Role.AUTHOR or ticket.active_wait() or not still_parked(ticket, task.pk):
        return False
    current = ticket.newest_task()
    return (
        current is not None
        and current == task
        and _unexplained_author_stop(current)
        and not set_aside_cards().filter(parked_task__ticket=ticket).exists()
        and _may_restart(current)
    )


def _investigate(ticket: Ticket) -> str:
    """Start the investigation task; the words saying why it was refused, or ``""`` once it is started."""
    try:
        ticket.schedule_implementing("debugging", reason=INVESTIGATE_REASON)
    except _REFUSALS as refusal:
        logger.info("blocked-work list: no investigation could be started on ticket %s", ticket.pk, exc_info=True)
        return _refusal_words(refusal)
    return ""


def _retire_parked(pairs: set[TaskPair], listed: list[Task]) -> tuple[list[int], bool]:
    """The tickets retired now, and whether a listed ticket still waits for its work to be saved."""
    ticket_ids: list[int] = []
    waiting = False
    for task in listed:
        if task_pair(task) not in pairs or not _still_set_aside(task):
            continue
        ticket = Ticket.objects.get(pk=task.ticket_id)
        if not retire_may_proceed(ticket):
            waiting = True
            continue
        unshipped = unshipped_work_paths(ticket)
        with transaction.atomic():
            ticket = Ticket.objects.select_for_update().get(pk=task.ticket_id)
            if not _still_set_aside(task):
                continue
            ticket.ignore()
            ticket.save(update_fields=["state", "extra"])
            escalate_unshipped_work_once(ticket, paths=unshipped)
            end_block(
                set_aside_cards().filter(parked_task__ticket_id=ticket.pk),
                "the ticket was retired after its work was saved",
                resolver_id="blocked_work_retired",
            )
            ticket_ids.append(ticket.pk)
    return ticket_ids, waiting
