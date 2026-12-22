"""The one definition of "the decision this question asks is already over".

It never imports ``deferred_question``, so that module can call it at record time without a cycle.
"""

from typing import TYPE_CHECKING, TypedDict, cast

from teatree.core.models.question_text import FOLDED_INTO
from teatree.core.models.shipping_hold import held_author_tickets

if TYPE_CHECKING:
    from teatree.core.models.deferred_question import DeferredQuestion
    from teatree.core.models.ticket import Ticket

HELD_REVIEW_MARKER_PREFIX = "held-review:"
HELD_SET_MARKER_PREFIX = "held-review:set:"
HELD_TICKETS_KEY = "held_tickets"
SETTLED_AT_RECORD = "record_subject_settled"


class HeldReviewHold(TypedDict):
    pk: int
    held_at: str


SUBJECT_RESOLVERS = (SETTLED_AT_RECORD, "subject_terminal")


def _fold_keeper(question: "DeferredQuestion") -> "DeferredQuestion":
    target = question.evidence.get(FOLDED_INTO) if isinstance(question.evidence, dict) else None
    if type(target) is int:
        return type(question).objects.filter(pk=target).first() or question
    return question


def dismissed_by_a_person(question: "DeferredQuestion") -> bool:
    """Dismissed by ``questions dismiss``, which a person or an ordered coordinator runs, or by no named resolver.

    The command records its caller as the resolver, so a named resolver alone never makes a dismissal automatic.
    """
    question = _fold_keeper(question)
    if question.answered_at is not None or question.dismissed_at is None:
        return False
    named = question.audits.filter(action="dismissed").exclude(resolver_id="")
    return question.resolved_via == type(question).ResolvedVia.LOCAL or not named.exists()


def may_ask_again(question: "DeferredQuestion", subject: "Ticket | None") -> bool:
    """Whether a dismissed *question* may be asked again about *subject*.

    Yes when it was withdrawn only because another subject finished, or when an automatic resolver withdrew it for
    any other reason than its own subject finishing. A person's dismissal or answer is never asked again.
    """
    question = _fold_keeper(question)
    if question.answered_at is not None or question.dismissed_at is None:
        return False
    if withdrawn_for_another_subject(question, subject):
        return True
    return (
        not dismissed_by_a_person(question)
        and not question.audits.filter(action="dismissed", resolver_id__in=SUBJECT_RESOLVERS).exists()
    )


def finished_subject_reason(question: "DeferredQuestion") -> str | None:
    if question.dedupe_marker.startswith(HELD_REVIEW_MARKER_PREFIX):
        return _held_review_reason(question)
    ticket = subject_ticket(question)
    if ticket is None:
        return None
    if ticket.state in type(ticket).finished_states():
        return f"the subject ticket is {ticket.state}"
    pull_requests = ticket.pull_requests.all()  # ty: ignore[unresolved-attribute]
    if pull_requests.filter(state=pull_requests.model.State.MERGED).exists() and not pull_requests.live().exists():
        return "every pull request of the subject is merged or closed"
    return None


def held_review_holds(question: "DeferredQuestion") -> list[HeldReviewHold]:
    context = question.evidence.get("private_context") if isinstance(question.evidence, dict) else None
    named = context.get(HELD_TICKETS_KEY) if isinstance(context, dict) else None
    pairs = named if isinstance(named, list) else []
    return [
        cast("HeldReviewHold", pair) for pair in pairs if isinstance(pair, dict) and {"pk", "held_at"} <= pair.keys()
    ]


def _held_review_reason(question: "DeferredQuestion") -> str | None:
    if not question.dedupe_marker.startswith(HELD_SET_MARKER_PREFIX):
        return "a held ticket is asked about only on the one card for every hold with a change to ship"
    still_held = held_author_tickets().filter(pk__in=[pair["pk"] for pair in held_review_holds(question)])
    return None if still_held.exists() else "none of the tickets it names is still held"


def blocks_a_merge(question: "DeferredQuestion") -> bool:
    ticket = subject_ticket(question)
    return ticket is not None and ticket.pull_requests.live().exists()  # ty: ignore[unresolved-attribute]


def subject_ticket(question: "DeferredQuestion") -> "Ticket | None":
    if question.parked_task is not None:
        return question.parked_task.ticket
    if question.task_session is not None:
        return question.task_session.ticket
    return None


def withdrawn_for_another_subject(question: "DeferredQuestion", subject: "Ticket | None") -> bool:
    """Whether *question* was withdrawn only because its own subject finished, and *subject* is not that one.

    Such a withdrawal decided nothing about the question, so it never holds the same words asked for other work.
    """
    if subject_ticket(question) == subject:
        return False
    return question.audits.filter(action="dismissed", resolver_id__in=SUBJECT_RESOLVERS).exists()
