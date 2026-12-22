"""The inbox: the owner cards the signed-in person may answer, each with its trail, answered here without any chat."""

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from django.http import HttpResponseBadRequest, HttpResponseForbidden
from django.shortcuts import redirect, render
from django.views.decorators.http import require_GET, require_POST

from teatree.core.modelkit.card_option import CardOption
from teatree.core.modelkit.question_card import QuestionCard
from teatree.core.models import DeferredQuestion, DeferredQuestionAudit, OperatorIdentity
from teatree.core.models.operator_identity import verified_identity
from teatree.core.models.owner_card_subject import ticket_title
from teatree.core.models.question_actions import is_action_question
from teatree.core.models.question_subject import subject_ticket
from teatree.core.operator_auth.dashboard_roles import DashRole, dashboard_role_of
from teatree.core.owner_question_message import owner_question_text
from teatree.core.review.outbound_wording import secret_refusal
from teatree.dash import audit
from teatree.dash.issue_link import issue_link
from teatree.dash.views.base import actor, nav_context
from teatree.dash.views.conversations import chat_context
from teatree.dash.waiting_cards import cards_waiting_for
from teatree.loop.owner_card_answer import answer_card_as_person, choose_card_option_as_person
from teatree.loop.question_binding_outcomes import TypedIn

if TYPE_CHECKING:
    from django.http import HttpRequest, HttpResponse


_ACTION_WORDS = {
    "answered": "Answered",
    "dismissed": "Set aside",
    "reopened": "Asked again",
    "not_applied": "Not carried out",
}


@dataclass(frozen=True, slots=True)
class InboxCard:
    """What a person needs to decide: the question, why it is asked, what is known, and what each answer does."""

    pk: int
    ask: str
    more_words: str
    asked_at: datetime
    about: tuple[str, str]
    why: str
    checked: tuple[str, ...]
    answer_choices: tuple[CardOption, ...]
    other_links: tuple[tuple[str, str], ...]
    quoted_words: str
    if_unanswered: str
    trail: tuple[tuple[datetime, str], ...]
    takes_words: bool


@dataclass(frozen=True, slots=True)
class KeptBackCard:
    """A question that waits and whose text nobody is shown."""

    pk: int
    asked_at: datetime
    about: tuple[str, str]


def _card(row: DeferredQuestion) -> InboxCard:
    card = QuestionCard.from_row(row.evidence, row.options_json)
    ask, _, more_words = owner_question_text(row).strip().partition("\n")
    return InboxCard(
        row.pk,
        ask,
        more_words.strip(),
        row.created_at,
        _about(row, card),
        card.why if card else "",
        card.checked if card else (),
        CardOption.parse_all(row.options_json),
        card.links if card else (),
        card.quoted or card.exhibit if card else "",
        card.if_unanswered if card else "",
        tuple((entry.resolved_at, _trail_line(entry)) for entry in row.audits.order_by("resolved_at", "pk")),
        takes_words=not is_action_question(row),
    )


def _kept_back(row: DeferredQuestion) -> KeptBackCard:
    """A card whose text holds a credential's value: what it is about, unless its title holds the value too."""
    title, url = _about(row, QuestionCard.from_row(row.evidence, row.options_json))
    return KeptBackCard(row.pk, row.created_at, ("", "") if secret_refusal(title, url) else (title, url))


def _about(row: DeferredQuestion, card: QuestionCard | None) -> tuple[str, str]:
    """The title and the web address of what the card is about; the ticket's own when the card names none."""
    if card is not None and card.about is not None:
        return card.about.title or card.about.url, issue_link(card.about.url)[0]
    ticket = subject_ticket(row)
    return (ticket_title(ticket) or f"Ticket {ticket.pk}", issue_link(ticket.issue_url)[0]) if ticket else ("", "")


def _trail_line(entry: DeferredQuestionAudit) -> str:
    said = entry.answer_text or entry.dismissed_reason or entry.note
    did = _ACTION_WORDS.get(entry.action, entry.action.replace("_", " ").capitalize())
    return f"{did}: {said}" if said else did


@require_GET
def inbox(request: "HttpRequest") -> "HttpResponse":
    waiting = cards_waiting_for(request.user)
    context = {
        **nav_context("dash:inbox"),
        **chat_context(request),
        "cards": [_card(row) for row in waiting.answerable],
        "kept_back": [_kept_back(row) for row in waiting.kept_back],
        "cards_waiting": sum(map(len, waiting)),
    }
    return render(request, "dash/inbox.html", context)


@require_POST
def inbox_answer(request: "HttpRequest", question_id: int) -> "HttpResponse":
    choice, text = request.POST.get("choice", ""), request.POST.get("answer", "").strip()
    if not (choice or text):
        return HttpResponseBadRequest("an answer needs words or a choice")
    if not (person := OperatorIdentity.objects.person_of_user(request.user.pk)):
        return HttpResponseForbidden("this sign-in names no registered person")
    admin = dashboard_role_of(request.user) is DashRole.ADMIN
    with verified_identity(person):
        outcome = (
            choose_card_option_as_person(question_id, choice, person=person, admin=admin, typed_in=TypedIn.INBOX_FORM)
            if choice
            else answer_card_as_person(question_id, text, person=person, admin=admin, typed_in=TypedIn.INBOX_FORM)
        )
    if outcome.refused:
        return HttpResponseForbidden("this card is not yours to answer")
    after = "answered" if outcome.answered else "already answered"
    audit.record(actor=actor(request), action="card:answer", target=str(question_id), after=after)
    return redirect("dash:inbox")
