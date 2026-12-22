"""What the decision model reads about a decision: the record up to the moment it is made, and nothing after it."""

import json
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta

from django.apps import apps
from django.db.models import QuerySet
from django.utils import timezone

from teatree.agents.decision import ModelView, StateWindow, Writer
from teatree.core.modelkit.answer_text import option_label
from teatree.core.modelkit.card_option import CardOption
from teatree.core.models import IncomingEvent, PendingChatInjection
from teatree.core.models.acting_admin import answering_person
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.question_subject import subject_ticket
from teatree.core.models.question_text import BUTTON_ANSWER_NOTE
from teatree.core.models.ticket_wanted_record import stored_verdict
from teatree.core.self_forge_identities import MergeRequestAuthor

MESSAGES_BEFORE = timedelta(hours=6)
PRECEDENTS = 40
_PART_CHARS = 40_000
_ITEM_CHARS = 2_000
_TICKET_EXTRA = ("issue_title", "description", "assessment_request", "review_context")
# The owner's message that settled a card is recorded at most this long before the answer, and a moment after it.
_REPLY_BEFORE = timedelta(minutes=2)
_REPLY_AFTER = timedelta(seconds=5)


@dataclass(frozen=True, slots=True)
class Closed[T]:
    """A closed question without its state: the state is always the one this module assembles."""

    instructions: str
    criteria: Mapping[str, str]
    decided: Callable[[str], T | None]
    label: Callable[[T], str | None]

    def on(self, state: str, *, writer: Writer, cut: bool = False) -> ModelView[T]:
        return ModelView(state, self.instructions, self.criteria, self.decided, self.label, writer, cut)


@dataclass(frozen=True, slots=True)
class CardContext:
    card: DeferredQuestion
    at: datetime

    @classmethod
    def of(cls, card: DeferredQuestion, at: datetime | None = None) -> "CardContext":
        return cls(card, at or timezone.now())

    def view[T](self, closed: Closed[T], *, lead: str, asked: str, reply: str) -> ModelView[T]:
        """Only an owner card's reply is their own; a card never recorded, such as a written case, has no history."""
        sections = (
            (
                ("Earlier cards on this topic, oldest first", self._earlier_cards()),
                ("Messages around the card, oldest first", self._messages()),
                ("How the owner answered earlier cards, oldest first", self._precedents()),
            )
            if self.card.pk is not None
            else ()
        )
        writer = Writer.OWNER if self.card.audience == DeferredQuestion.Audience.ADMIN_QUESTION else Writer.OTHERS
        return _fitted(closed, [lead, asked, *self._record()], sections, (f"Owner's reply: {reply}", writer))

    def _record(self) -> list[str]:
        parts = [f"Card evidence: {_json(self.card.evidence)}"] if self.card.evidence else []
        if (ticket := subject_ticket(self.card)) is not None:
            extra = ticket.extra if isinstance(ticket.extra, dict) else {}
            forge_text = (
                {
                    "short_description": ticket.short_description,
                    "context": ticket.context,
                    **{key: extra[key] for key in _TICKET_EXTRA if extra.get(key)},
                }
                if written_by(repositories=[ticket.issue_url]) is Writer.OWN_REPOSITORY
                else {}
            )
            record = {"issue_url": ticket.issue_url, "kind": ticket.kind, "repos": ticket.repos, **forge_text}
            if (verdict := stored_verdict(ticket)) is not None:
                record["verdict_on_whether_the_work_is_wanted"] = asdict(verdict)
            parts.append(f"Ticket: {_json(record)}")
        return parts

    def _earlier_cards(self) -> list[str]:
        if not self.card.topic_key:
            return []
        earlier = DeferredQuestion.objects.filter(topic_key=self.card.topic_key, created_at__lt=self.card.created_at)
        return [
            f"- {row.question} -> {row.answer_text if row.answered_at and row.answered_at <= self.at else 'unanswered'}"
            for row in earlier.exclude(pk=self.card.pk).order_by("created_at")
        ]

    def _messages(self) -> list[str]:
        if not self.card.slack_channel:
            return []
        around = PendingChatInjection.objects.filter(
            channel=self.card.slack_channel,
            received_at__gte=self.card.created_at - MESSAGES_BEFORE,
            received_at__lte=self.at,
            user_id__in={"", *_admin_chat_ids()},
        )
        return [
            f"- {row.received_at:%Y-%m-%d %H:%M} {row.user_id or 'factory'}: {row.text}"
            for row in around.order_by("received_at")
        ]

    def _precedents(self) -> list[str]:
        answered = (
            DeferredQuestion.objects.filter(
                audience=DeferredQuestion.Audience.ADMIN_QUESTION,
                answered_at__lt=self.at,
                resolved_via__in=DeferredQuestion.ADMIN_ANSWER_CHANNELS,
            )
            .exclude(resolved_via=DeferredQuestion.ResolvedVia.OPERATOR)
            .exclude(options_json="")
            .exclude(pk=self.card.pk)
            .prefetch_related("audits")
            .order_by("-answered_at")[:PRECEDENTS]
        )
        precedents = []
        for row in reversed(answered):
            labels = ", ".join(option.label for option in CardOption.parse_all(row.options_json))
            precedents.append(
                f"- Card: {row.question} | options: {labels} | owner wrote: {_owner_act(row)} "
                f"| settled: {option_label(row.answer_text)}"
            )
        return precedents


def text_view[T](
    closed: Closed[T], *, lead: str, text: str, writer: Writer, beside: tuple[str, Sequence[str]] = ("", ())
) -> ModelView[T]:
    """A text read whole, as the language model reads it; the client cuts it past the window and records the cut.

    The items *beside* it come first under their heading, newest kept within the room the text leaves.
    """
    if beside[1]:
        return _fitted(closed, [lead], [(beside[0], list(beside[1]))], (text, writer))
    return closed.on(f"{lead}\n{text}", writer=writer)


def written_by(*, sender: str = "", repositories: Collection[str] = ()) -> Writer:
    """An admin's chat message is the owner's; forge text is theirs only when every repository is in their namespace."""
    if sender:
        return Writer.OWNER if sender in _admin_chat_ids() else Writer.OTHERS
    if repositories and all(MergeRequestAuthor.namespace_is_ours(url) for url in repositories):
        return Writer.OWN_REPOSITORY
    return Writer.OTHERS


def owner_reply(card: DeferredQuestion) -> str:
    """The owner's own Slack message that settled *card*, never the stored answer, which another hand may have typed."""
    if card.answered_at is None:
        return ""
    latest = (
        owner_messages()
        .filter(received_at__gte=card.answered_at - _REPLY_BEFORE, received_at__lte=card.answered_at + _REPLY_AFTER)
        .order_by("-received_at")
        .first()
    )
    return latest.body.strip() if latest is not None else ""


def owner_messages() -> QuerySet[IncomingEvent]:
    """The admins' own Slack messages, known by their sender: a stored row's provenance may predate its stamp."""
    return IncomingEvent.objects.filter(source=IncomingEvent.Source.SLACK, actor__in=_admin_chat_ids()).exclude(body="")


def owner_answered(card: DeferredQuestion) -> bool:
    """An admin's answer given in person, on any surface; a session, a rule or an agent answered the others for them."""
    return card.answered_by_an_admin and bool(answering_person(card))


def tapped(card: DeferredQuestion) -> bool:
    return any(audit.note == BUTTON_ANSWER_NOTE for audit in card.audits.all())


def _owner_act(card: DeferredQuestion) -> str:
    return "a button" if tapped(card) else owner_reply(card) or "no words recorded"


def _fitted[T](
    closed: Closed[T], required: Sequence[str], sections: Sequence[tuple[str, list[str]]], reply: tuple[str, Writer]
) -> ModelView[T]:
    """Required parts first, then each list newest first within the room left; any trim marks the view cut."""
    tail, writer = reply
    parts = [part[:_PART_CHARS] for part in required if part]
    cut = any(len(part) > _PART_CHARS for part in required)
    room = StateWindow.room(closed.instructions, closed.criteria) - sum(StateWindow.size(part) + 1 for part in parts)
    room -= StateWindow.size(tail)
    for heading, items in sections:
        kept: list[str] = []
        room -= StateWindow.size(heading) + 2
        for item in reversed(items):
            cut = cut or len(item) > _ITEM_CHARS
            if StateWindow.size(item[:_ITEM_CHARS]) + 1 > room:
                cut = True
                break
            kept.append(item[:_ITEM_CHARS])
            room -= StateWindow.size(kept[-1]) + 1
        if kept:
            parts.append("\n".join([f"{heading}:", *reversed(kept)]))
    return closed.on("\n".join([*parts, tail] if tail else parts), writer=writer, cut=cut)


def _admin_chat_ids() -> frozenset[str]:
    return apps.get_model("ops", "Operator").objects.admin_slack_ids()


def _json(value: object) -> str:
    return json.dumps(value, default=str, ensure_ascii=False)


__all__ = [
    "MESSAGES_BEFORE",
    "PRECEDENTS",
    "CardContext",
    "Closed",
    "owner_answered",
    "owner_messages",
    "owner_reply",
    "tapped",
    "text_view",
    "written_by",
]
