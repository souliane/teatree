"""The owner answers work still waits on: the one set the planning scanner and the transcript keep set read."""

from django.db.models import Q, QuerySet

from teatree.core.modelkit.owner_decision import DESIGN_DECISIONS, PLANNING_MARKER
from teatree.core.models import DeferredQuestion, Task, Ticket
from teatree.core.models.answer_resumes import task_an_answer_resumes
from teatree.core.overlays.repo_ownership import CORE_OVERLAY_NAME
from teatree.core.owner_dm.question_ticket import single_question_ticket_id

_REPLANNING_CARD = Q(
    dedupe_marker__startswith=PLANNING_MARKER, evidence__decision__in=[decision.value for decision in DESIGN_DECISIONS]
)


def replanned_ticket(card: DeferredQuestion) -> Ticket | None:
    """The ticket whose plan an answer to planning *card* redoes: only the core overlay's tickets are replanned."""
    return Ticket.objects.filter(pk=single_question_ticket_id(card), overlay=CORE_OVERLAY_NAME).first()


def planning_replans_owed(cards: QuerySet[DeferredQuestion] | None = None) -> list[tuple[DeferredQuestion, Ticket]]:
    """Answered design cards still owed a replan. The scanner supplies locked rows."""
    candidates = DeferredQuestion.objects.all() if cards is None else cards
    owed = candidates.filter(
        _REPLANNING_CARD,
        resolved_via__in=DeferredQuestion.ADMIN_ANSWER_CHANNELS,
        answered_at__isnull=False,
        applied_at__isnull=True,
        dismissed_at__isnull=True,
    )
    return [(card, ticket) for card in owed if (ticket := replanned_ticket(card)) is not None]


def tasks_an_answer_will_resume() -> list[Task]:
    """What answering a pending owner question, or redoing a plan on an admin's answer, would resume."""
    parked = DeferredQuestion.pending().filter(parked_task__isnull=False).select_related("parked_task__parent_task")
    planning = [card for card in DeferredQuestion.pending().filter(_REPLANNING_CARD) if replanned_ticket(card)]
    cards = [*parked, *planning, *(card for card, _ticket in planning_replans_owed())]
    return [task for task in map(task_an_answer_resumes, cards) if task is not None]
