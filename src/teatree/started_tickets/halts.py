"""The core's halt questions about a started ticket, and how the ladder supersedes them once it acts."""

from django.db.models import Q

from teatree.core.modelkit.card_composition import investigation_hold, wording_failures
from teatree.core.models import Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.loop import owner_card_composer
from teatree.loop.question_subjects import SubjectIndex
from teatree.started_tickets.asks import CORE_HALT_PREFIXES, SUPERSEDED_BY, AskKind, pending_asks


def _core_halt() -> Q:
    """Core halt questions still pending, or answered and never acted on."""
    halt = Q()
    for prefix in CORE_HALT_PREFIXES:
        halt |= Q(dedupe_marker__startswith=prefix)
    return halt & Q(dismissed_at__isnull=True, applied_at__isnull=True)


def core_halt_questions() -> list[tuple[DeferredQuestion, tuple[int, ...]]]:
    """Each core halt question with its subject ticket pks."""
    rows = list(DeferredQuestion.objects.filter(_core_halt()).order_by("pk"))
    index = SubjectIndex.build(rows)
    return [(row, tuple(index.ticket_ids_for(row) or ())) for row in rows]


def is_single_subject_core_halt(row: DeferredQuestion) -> bool:
    """One row's answer, read without resolving every core halt's subjects."""
    if not DeferredQuestion.objects.filter(_core_halt(), pk=row.pk).exists():
        return False
    return len(SubjectIndex.build([row]).ticket_ids_for(row) or ()) == 1


def supersede(questions: list[DeferredQuestion], action: str) -> None:
    for question in questions:
        if question.answered_at is None:
            question.mark_stale(f"superseded by the {SUPERSEDED_BY} ({action})", resolver_id=SUPERSEDED_BY)


def core_halts_of(ticket: Ticket) -> list[DeferredQuestion]:
    return [question for question, subjects in core_halt_questions() if set(subjects) == {ticket.pk}]


def word_halt_now(ticket: Ticket) -> None:
    """Word a ticket's halt card ahead of the poster's two-per-pass queue; a failed turn leaves it to the poster."""
    ask = pending_asks().get(ticket.pk)
    if ask is None or ask.kind is not AskKind.HALT:
        return
    card = ask.question
    untried = not wording_failures(card.evidence) and not investigation_hold(card.evidence)
    if card.composed_at is None and untried:
        owner_card_composer.settle(card, owner_card_composer.compose_row(card))
