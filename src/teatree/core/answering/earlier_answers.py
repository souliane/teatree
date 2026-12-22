"""Show the owner's recorded answer before a repeat card is raised; code never answers for them."""

from datetime import timedelta
from functools import reduce
from operator import or_

from django.db.models import Q
from django.utils import timezone

from teatree.core.modelkit.owner_decision import DESIGN_DECISIONS, DIFFERS_PREFIX, delegable_decision
from teatree.core.modelkit.question_card import URL, QuestionCard
from teatree.core.modelkit.text_words import distinctive_words, words_in
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.question_actions import RELEASED_MARKER_PREFIX
from teatree.core.models.question_text import question_fingerprint

EARLIER_ANSWER_WINDOW = timedelta(hours=24)
MAX_SHOWN_ANSWERS = 3
MAX_SHOWN_CHARS = 120
#: Subject words two design questions must share to be about one subject.
SAME_SUBJECT_WORDS = 3
_SHORTEST_SUBJECT_WORD = 5
#: Words nearly every factory card uses, on top of the generic ones.
_FACTORY_STOP_WORDS = frozenset(
    {
        "after",
        "could",
        "every",
        "first",
        "instead",
        "other",
        "still",
        "factory",
        "ticket",
        "admin",
        "approve",
        "change",
        "merge",
        "owner",
        "question",
        "request",
    }
)


def _subject_words(question: str) -> set[str]:
    stems = {word.removesuffix("s") for word in words_in(URL.sub(" ", question))}
    return distinctive_words(stems, min_length=_SHORTEST_SUBJECT_WORD, stop=_FACTORY_STOP_WORDS)


def _admin_design_answers_about(question: str) -> list[DeferredQuestion]:
    """The admins' answers to a design question on *question*'s subject, of any age, on any ticket or none."""
    asked, subject = question_fingerprint(question), _subject_words(question)
    # A subject match holds one of these words and an exact repeat holds the longest token: no other row is read.
    named = {*subject, max(question.split(), key=len, default="")} - {""}
    if not named:
        return []
    answered = (
        DeferredQuestion.objects.owner_channel_answers(*DESIGN_DECISIONS)
        .exclude(dedupe_marker__startswith=RELEASED_MARKER_PREFIX)
        .filter(reduce(or_, (Q(question__icontains=word) for word in named)))
    )
    return [
        row
        for row in answered
        if row.answered_by_an_admin
        and (
            question_fingerprint(row.question) == asked
            or len(subject & _subject_words(row.question)) >= SAME_SUBJECT_WORDS
        )
    ]


def earlier_answer_problem(ticket_id: int | None, card: QuestionCard, question: str, marker: str) -> str:
    """Why *card* must wait: an earlier answer may already decide it and the card does not say how it differs.

    A one-time approval reads its ticket's last day; a design question also reads every admin answer on its subject.
    The same question answered on this ticket under the same *marker* is no problem here: its dedupe hands the
    answer back. Under another marker nothing does, so the answer is shown.
    """
    if card.why.strip().startswith(DIFFERS_PREFIX):
        return ""
    design = delegable_decision(card.decision)
    since = timezone.now() - EARLIER_ANSWER_WINDOW
    on_ticket = []
    if ticket_id is not None:
        on_ticket = list(
            DeferredQuestion.objects.owner_answers_on_ticket(ticket_id, card.decision, since=None if design else since)
        )
    asked = question_fingerprint(question)
    if marker and any(
        question_fingerprint(answer.question) == asked and answer.dedupe_marker == marker for answer in on_ticket
    ):
        return ""
    last_day = [answer for answer in on_ticket if answer.answered_at >= since]
    on_subject = _admin_design_answers_about(question) if design else []
    found = {row.pk: row for row in [*last_day, *on_subject]}
    if not found:
        return ""
    newest = sorted(found.values(), key=lambda row: (row.answered_at, row.pk), reverse=True)[:MAX_SHOWN_ANSWERS]
    shown = "; ".join(
        f"{answer.question[:MAX_SHOWN_CHARS]!r} -> {answer.answer_text[:MAX_SHOWN_CHARS]!r}" for answer in newest
    )
    return (
        f"the owner already answered a question that may decide this one ({shown}). "
        "If that answer settles yours, carry on with it. If it does not cover what you now ask "
        f"(a one-time approval covers only its own action), start the card's why with {DIFFERS_PREFIX!r} "
        "and say what is new"
    )
