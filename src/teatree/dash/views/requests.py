"""The requests page: every agent request in the one question store, what settled it, and this week's admin cards."""

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Final

from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.http import require_GET

from teatree.core.asking.resolution import CardClass, Resolution, ResolvedBy, card_class, resolution_of
from teatree.core.modelkit.phase_words import phase_words
from teatree.core.models import DeferredQuestion
from teatree.dash.views.base import nav_context
from teatree.utils.command_redaction import redact_secrets

if TYPE_CHECKING:
    from django.http import HttpRequest, HttpResponse

PAGE_SIZE: Final = 200
_WEEK: Final = timedelta(days=7)


_ANSWERED_BY: Final = {
    ResolvedBy.STANDING_RULE: "A rule of yours answered",
    ResolvedBy.EARLIER_ANSWER: "An earlier answer settled it",
    ResolvedBy.ADMIN: "An administrator answered",
    ResolvedBy.REQUESTER: "The person who asked for the work answered",
}


@dataclass(frozen=True, slots=True)
class CardTally:
    card_class: CardClass
    issued: int


@dataclass(frozen=True, slots=True)
class RequestRow:
    pk: int
    agent: str
    ask: str
    asked_at: datetime
    resolution: Resolution | None

    @property
    def settled_words(self) -> str:
        """Who or what answered, and after how long."""
        if self.resolution is None:
            return ""
        minutes = self.resolution.minutes
        after = "within a minute" if minutes <= 1 else f"after {minutes} minutes"
        return f"{_ANSWERED_BY[self.resolution.resolved_by]} {after}"


def _agent(row: DeferredQuestion) -> str:
    if (task := row.parked_task) is not None:
        return f"{phase_words(task.phase)}, TODO-{task.pk}"
    if (session := row.task_session) is not None:
        return f"{phase_words(session.agent_id)}, session {session.pk}"
    return "TeaTree itself"


def _rows() -> list[RequestRow]:
    newest = (
        DeferredQuestion.objects.select_related("parked_task", "task_session")
        .prefetch_related("audits")
        .order_by("-created_at", "-pk")[:PAGE_SIZE]
    )
    return [
        RequestRow(row.pk, _agent(row), redact_secrets(row.question), row.created_at, resolution_of(row))
        for row in newest
    ]


def _weekly_cards() -> list[CardTally]:
    cards = DeferredQuestion.objects.filter(
        audience=DeferredQuestion.Audience.ADMIN_QUESTION, created_at__gte=timezone.now() - _WEEK
    ).only("audience", "evidence")
    counted = Counter(card_class(row) for row in cards)
    return [CardTally(kind, counted[kind]) for kind in CardClass]


@require_GET
def requests(request: "HttpRequest") -> "HttpResponse":
    context = {**nav_context("dash:requests"), "rows": _rows(), "weekly_cards": _weekly_cards()}
    return render(request, "dash/requests.html", context)
