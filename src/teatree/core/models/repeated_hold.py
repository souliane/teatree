"""How a held code review's rework goes ahead, however often the review held: the factory's next step, never a stop.

A review that holds again names a rule or fact that blocks the fix. The factory states it and takes the next step
itself: one round that names the blocking finding and changes the approach. Only when that round is spent and the
review still holds does it ask for help, always through the blocked step, with options that all go on.
"""

import dataclasses

from django.db.models import Max

from teatree.core.modelkit.answer_text import FINDING_NOT_REAL, KEEP_CLOSED_AND_RETRY
from teatree.core.modelkit.fix_round_decision import smaller_steps_option
from teatree.core.modelkit.phases import phase_spellings
from teatree.core.modelkit.plain_sentence import plain_words
from teatree.core.modelkit.question_card import CardOption
from teatree.core.models.blocked_step import MARKER_PREFIX, BlockedCause, BlockedStep, blocked
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.newest_task import newest_of
from teatree.core.models.self_review import REPEAT_SUBJECT, SelfReview, is_blocking, repeat_occurrence
from teatree.core.models.ticket import Ticket
from teatree.core.repair_loop import max_phase_iterations

APPROACH_MARKER = "The code review has held this change"
ONE_MORE_FIX = "One more fix round"
_SUBJECT_HOLD = "a code review that keeps holding the change"


def queue_rework(ticket: Ticket, review: SelfReview) -> None:
    """Queue *review*'s rework; once the review keeps holding, the rework changes approach, then help is asked for."""
    review_task = ticket.tasks.get(pk=review.task_pk)
    repeats = review.repeats_a_reworked_blocker and not review.admin_chose(ticket, KEEP_CLOSED_AND_RETRY)
    earlier_laps = {held.task_pk for held in SelfReview.newest_holds(ticket)} - {review.task_pk}
    if not review.holds_on_a_blocker or not (repeats or len(earlier_laps) >= max_phase_iterations(ticket, "reviewing")):
        ticket.schedule_self_review_rework(review_task, review)
    elif not _approach_changed_since_last_answer(ticket):
        ticket.schedule_self_review_rework(review_task, review, approach=_named_approach(review, len(earlier_laps) + 1))
    elif repeats:
        _ask_whether_the_finding_is_real(ticket, review)
    else:
        _ask_for_help(ticket, review, laps=len(earlier_laps) + 1)


def _named_approach(review: SelfReview, laps: int) -> str:
    blocking = [held for held in review.findings if is_blocking(held.finding)] or [
        held for held in review.findings if held.finding.unproved_blocker
    ]
    rule = plain_words(blocking[0].finding.summary) if blocking else "a blocking finding"
    return (
        f"{APPROACH_MARKER} {laps} times, and the same blocking finding stands: {rule}. "
        "Take a different approach than the earlier rounds: fix that one finding on its own first, commit it, "
        "then address the rest."
    )


def _approach_changed_since_last_answer(ticket: Ticket) -> bool:
    answered = DeferredQuestion.objects.filter(
        dedupe_marker__startswith=f"{MARKER_PREFIX}{ticket.pk}:", answered_at__isnull=False
    ).aggregate(at=Max("answered_at"))["at"]
    rounds = ticket.tasks.filter(phase__in=phase_spellings("coding"), execution_reason__contains=APPROACH_MARKER)
    return (rounds.filter(created_at__gt=answered) if answered is not None else rounds).exists()


def _ask_for_help(ticket: Ticket, review: SelfReview, *, laps: int) -> None:
    review_task = ticket.tasks.get(pk=review.task_pk)
    fix_round = newest_of(ticket.tasks.filter(phase__in=phase_spellings("coding")))
    blocked(
        BlockedStep(
            cause=BlockedCause.REPEATED_FAILURE,
            subject=_SUBJECT_HOLD,
            ask="The code review held this change again, so what approach should the next round take?",
            stuck=f"The code review held this change {laps} times, and blocking findings remain after each fix round.",
            checked=(
                f"The code review held the change {laps} times in this delivery.",
                "A round that named the blocking finding and changed the approach was also held.",
            ),
            options=(
                dataclasses.replace(
                    smaller_steps_option("I continue with the smallest part of the findings that can be committed."),
                    recommended=True,
                ),
                CardOption(ONE_MORE_FIX, "I continue the last fix round on the findings of the newest review."),
            ),
            task=fix_round or review_task,
            occurrence=str(review.task_pk),
            occurrences=laps,
        )
    )


def _ask_whether_the_finding_is_real(ticket: Ticket, review: SelfReview) -> None:
    fix_round = newest_of(ticket.tasks.filter(phase__in=phase_spellings("coding")))
    blocked(
        BlockedStep(
            cause=BlockedCause.GUARD_DECISION,
            subject=REPEAT_SUBJECT,
            ask="Should the review keep holding the change after it found the same problem again following a fix?",
            stuck="The same blocking finding stands after one completed fix, so the review keeps holding the change.",
            checked=(
                "The review named the same blocking finding twice in a row, at two different versions of the change.",
                "A fix for the first finding was completed between the two reviews.",
                "The file the finding names did not change between the two versions.",
            ),
            options=(
                CardOption(
                    KEEP_CLOSED_AND_RETRY, "I keep the merge request closed and queue one more fix.", recommended=True
                ),
                CardOption(FINDING_NOT_REAL, "I record the finding as dismissed by you and let the review pass."),
            ),
            task=fix_round or ticket.tasks.get(pk=review.task_pk),
            occurrence=repeat_occurrence(review),
        )
    )
