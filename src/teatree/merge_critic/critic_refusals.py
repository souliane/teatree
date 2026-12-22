"""A merge critic whose verdict was refused every time it ran: only an admin's go-ahead starts a fresh one."""

import logging

from django.db import OperationalError, transaction
from django.db.models import QuerySet
from django.utils import timezone

from teatree.core.modelkit.answer_text import option_label
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import CardOption, QuestionCard
from teatree.core.models import CriticDispatch, DeferredQuestion, Ticket
from teatree.core.models.blocked_work import CHASE_AFTER
from teatree.core.models.owner_card_subject import merge_request_subject
from teatree.core.models.per_head_claim import MAX_DISPATCH_ATTEMPTS
from teatree.merge_critic.critic_retry import ParkedCritic, parked_critic, release_parked_critic

logger = logging.getLogger(__name__)

CARD_PREFIX = "critic-refused:"
_RUN_AGAIN, _NOT_NOW = "Run it again", "Not now"


def _asks(dispatch_pk: int) -> QuerySet[DeferredQuestion]:
    return DeferredQuestion.objects.filter(dedupe_marker__startswith=f"{CARD_PREFIX}{dispatch_pk}:").order_by("pk")


def _goes_on(question: DeferredQuestion) -> bool:
    """Whether an admin tapped the go-ahead; a refusal, a typed reply, a dismissal and a non-admin answer never are."""
    return question.answered_by_an_admin and option_label(question.answer_text).casefold() == _RUN_AGAIN.casefold()


def _chase_due(newest: DeferredQuestion) -> bool:
    """The owner is asked again once a go-ahead was applied, or a day after any other answer or a dismissal."""
    if newest.answered_at is not None:
        return newest.applied_at is not None and (
            _goes_on(newest) or timezone.now() - newest.answered_at >= CHASE_AFTER
        )
    return newest.dismissed_at is not None and timezone.now() - newest.dismissed_at >= CHASE_AFTER


def _ask_once(parked: ParkedCritic, url: str) -> None:
    asked = list(_asks(parked.dispatch_pk))
    if asked and not _chase_due(asked[-1]):
        return
    card = QuestionCard(
        decision=AdminDecision.MONEY_OR_PLAN,
        checked=(
            f"The critic judged this branch, but its answer was refused {parked.attempts} times.",
            "The reason is on the status note of the merge request.",
        ),
        blocker="Only the owner can decide to spend more critic runs on one merge request.",
        why="Each further critic run is spent on this one merge request, so the owner decides whether it is worth it.",
        options=(
            CardOption(_RUN_AGAIN, "start a fresh critic that is told exactly what it has to answer", recommended=True),
            CardOption(_NOT_NOW, "start no critic now; I ask you again in a day"),
        ),
        if_unanswered="The merge request keeps its failed check, and I bump this card until you answer.",
        about=merge_request_subject(url),
    )
    DeferredQuestion.record(
        f"Run the merge check again on <{url}|this merge request>, after the critic's answer was refused "
        f"{parked.attempts} times?",
        dedupe_marker=f"{CARD_PREFIX}{parked.dispatch_pk}:{len(asked) + 1}",
        card=card,
    )


def ask_or_release(ticket: Ticket, head: str, url: str) -> None:
    """Ask the owner once about a refused critic; release a parked one that is due, never a refused one."""
    parked = parked_critic(ticket, head)
    if parked is not None and parked.refusal:
        _ask_once(parked, url)
    release_parked_critic(ticket, head)


def _run_again_once(question: DeferredQuestion) -> int:
    claimed = DeferredQuestion.objects.filter(pk=question.pk, applied_at__isnull=True).update(applied_at=timezone.now())
    if not (claimed and _goes_on(question)):
        return 0
    return CriticDispatch.objects.filter(
        pk=int(question.dedupe_marker.split(":")[1]),
        state=CriticDispatch.State.DISPATCHED,
        attempts__gte=MAX_DISPATCH_ATTEMPTS,
    ).update(attempts=0, deadline=timezone.now())


def apply_run_again_answers() -> int:
    """Open a fresh window of attempts for every admin go-ahead; a refusal re-arms nothing."""
    answered = DeferredQuestion.objects.filter(
        dedupe_marker__startswith=CARD_PREFIX, answered_at__isnull=False, applied_at__isnull=True
    )
    reopened = 0
    for question in answered:
        try:
            with transaction.atomic():
                reopened += _run_again_once(question)
        except OperationalError:
            logger.exception("critic refusal answer %s hit the database; the next scan retries it", question.pk)
    return reopened
