"""The stored text of an answered card: the option's label on the first line, the admin's own words after it."""

from collections.abc import Iterable

from django.db.models import Q

#: The evidence key of a card an admin settled with an order: the task carrying the order out, 0 when none.
ORDER_KEY = "started_ticket_reply_to_coordinator"
#: The stop earlier cards offered: a stored answer carrying it starts nothing; no card offers it now.
STOP_HERE = "Stop here"
#: The two answers of the repeated-blocker card: the review replay carries each out itself, so neither resumes a task.
FINDING_NOT_REAL = "This finding is not real"
KEEP_CLOSED_AND_RETRY = "Keep it closed and retry"
#: The stops earlier cards offered, as stored answers carry them.
STOP_LABELS = (STOP_HERE, "Leave it", "Keep it stopped")
_RESUMES_NOTHING = frozenset(label.casefold() for label in (*STOP_LABELS, FINDING_NOT_REAL, KEEP_CLOSED_AND_RETRY))


def qualified_answer(label: str, words: str) -> str:
    return f"{label}\n{words.strip()}"


def option_label(answer_text: str) -> str:
    return answer_text.partition("\n")[0].strip()


def bare_answer(answer_text: str) -> str:
    return option_label(answer_text).casefold().strip(" .!")


def stops_here(answer_text: str) -> bool:
    """Whether an answer resumes no task: an old stop, or an answer the review replay carries out by itself."""
    return " ".join(option_label(answer_text).casefold().split()) in _RESUMES_NOTHING


def owner_words(answer_text: str) -> str:
    return answer_text.partition("\n")[2].strip()


def answered_with(labels: Iterable[str], *, ignore_case: bool = False) -> Q:
    """Rows whose stored answer is one of *labels*, with or without the admin's words after it."""
    exact, prefix = ("iexact", "istartswith") if ignore_case else ("exact", "startswith")
    chosen = Q(pk__in=())
    for label in labels:
        chosen |= Q(**{f"answer_text__{exact}": label}) | Q(**{f"answer_text__{prefix}": f"{label}\n"})
    return chosen
