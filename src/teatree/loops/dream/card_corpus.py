"""Phase-1 member source: each settled Slack card with the conversation under it, as one member.

The owner-DM source (:mod:`teatree.loops.dream.slack_corpus`) holds a person's messages and leaves
the factory's out, so a card and the exchange under it were never read together. A card member carries
the question and its options, how and by whom the card was settled, how long it waited, whether it was
asked again, the replies of registered people under it and the factory's answers. The factory's lines are
tagged as the assistant and are context only: a correction comes only from a person's line.

**Fails closed.** With no registered person id the source yields nothing, and a reply from any other id
is not read. **Window.** A scheduled pass reads the cards whose newest activity is past the card
watermark on ``DreamRunMarker`` and inside the retention age, oldest first, at most :data:`_MAX_CARDS`;
the watermark moves only once those cards are distilled. A manual ``since`` reads every card with
activity since then and moves nothing. A card is read only once its newest activity is :data:`_APPLY_GRACE` old,
so its first read already shows whether its answer was applied. Bodies ride on the member, so no second
plain-text copy lands on disk.
"""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from django.db.models import Q

from teatree.core.modelkit.source_reference import CARD_SOURCE_ROOT
from teatree.core.models import DeferredQuestion, DreamRunMarker, PendingChatInjection, ReplyDispatch
from teatree.core.models.question_text import exact_label, option_labels
from teatree.core.owner_dm.card_topics import topic_key
from teatree.core.retention.owner_registry import dream_person_ids
from teatree.loops.dream._shared import SLACK_CARD_KIND
from teatree.loops.dream.replay import TranscriptMember
from teatree.loops.dream.slack_corpus import render_turn
from teatree.loops.dream.transcript_reads import CardReadMark
from teatree.loops.dream.transcript_retention import SECONDS_PER_DAY, TRANSCRIPT_RETENTION_DAYS

if TYPE_CHECKING:
    from django.db.models import QuerySet

logger = logging.getLogger(__name__)

_MAX_CARDS = 200
_APPLY_GRACE = timedelta(hours=1)
_RESOLVED_VIA = DeferredQuestion.ResolvedVia

PERSON_RESOLUTIONS = frozenset({_RESOLVED_VIA.SLACK, _RESOLVED_VIA.LOCAL, _RESOLVED_VIA.OPERATOR, _RESOLVED_VIA.PERSON})
_SETTLED_BY = {
    _RESOLVED_VIA.SLACK: "an admin",
    _RESOLVED_VIA.LOCAL: "an admin",
    _RESOLVED_VIA.OPERATOR: "an admin",
    _RESOLVED_VIA.PERSON: "a colleague",
    _RESOLVED_VIA.POLICY: "policy",
    _RESOLVED_VIA.STALE: "the stale drain",
    _RESOLVED_VIA.AGENT: "an agent",
}


@dataclass(frozen=True, slots=True)
class CardConversation:
    """One settled card with what was said under it, until the next card in its thread."""

    card: DeferredQuestion
    replies: tuple[PendingChatInjection, ...]
    answers: tuple[ReplyDispatch, ...]

    @classmethod
    def read(cls, card: DeferredQuestion, people: frozenset[str]) -> "CardConversation":
        root = card.thread_ts or card.slack_ts
        next_card = (
            DeferredQuestion.objects.filter(slack_channel=card.slack_channel, slack_ts__gt=card.slack_ts)
            .filter(Q(thread_ts=root) | Q(slack_ts=root))
            .order_by("slack_ts")
            .first()
        )
        replies = PendingChatInjection.objects.filter(
            channel=card.slack_channel, thread_ts=root, slack_ts__gt=card.slack_ts, user_id__in=people
        )
        answers = ReplyDispatch.objects.filter(
            status=ReplyDispatch.Status.SENT,
            target_ref=f"{card.slack_channel}/{root}",
            dispatched_at__gte=card.created_at,
        )
        if next_card is not None:
            replies = replies.filter(slack_ts__lt=next_card.slack_ts)
            answers = answers.filter(dispatched_at__lt=next_card.created_at)
        return cls(card, tuple(replies.order_by("slack_ts")), tuple(answers.order_by("dispatched_at")))

    @property
    def settled_at(self) -> datetime:
        return self.card.answered_at or self.card.dismissed_at or self.card.created_at

    @property
    def activity_at(self) -> datetime:
        return max([self.settled_at, *(reply.received_at for reply in self.replies)])

    def repeats(self) -> list[DeferredQuestion]:
        """The other cards with this card's question, topic and marker chain: the same card raised once more."""
        topic = topic_key(self.card)
        same_question = DeferredQuestion.objects.filter(question=self.card.question).exclude(pk=self.card.pk)
        return [
            other for other in same_question.filter(_marker_chain(self.card.dedupe_marker)) if topic_key(other) == topic
        ]

    def asked_before_and_after(self) -> tuple[int, int]:
        asked_at = [other.created_at for other in self.repeats()]
        return sum(at < self.card.created_at for at in asked_at), sum(at > self.card.created_at for at in asked_at)


def _marker_chain(marker: str) -> Q:
    """Markers on one chain: *marker*, the markers it came from by ``ask_again`` and the ones raised from it."""
    ancestors = [marker]
    while marker.rpartition(":")[2].isdecimal():
        marker = marker.rpartition(":")[0]
        ancestors.append(marker)
    return Q(dedupe_marker__in=ancestors) | Q(dedupe_marker__startswith=f"{ancestors[0]}:")


def card_member_path(card_pk: int) -> Path:
    return Path(CARD_SOURCE_ROOT) / str(card_pk)


def card_members(*, since: datetime | None) -> list[TranscriptMember]:
    people = dream_person_ids()
    if not people:
        logger.warning(
            "dream replay: no registered person id, so Slack card conversations are NOT in the replay corpus "
            "this pass (failing closed rather than mining unattributed messages).",
        )
        return []
    start = _window_start(since)
    settled_before = datetime.now(tz=UTC) - _APPLY_GRACE
    conversations = [CardConversation.read(card, people) for card in _candidates(start, people).order_by("pk")]
    fresh = sorted(
        (
            c
            for c in conversations
            if c.activity_at <= settled_before and _is_past(c.activity_at, start, inclusive=since is not None)
        ),
        key=lambda conversation: conversation.activity_at,
    )
    if len(fresh) > _MAX_CARDS:
        logger.warning(
            "dream replay: the card source hit its %d-card cap; the newer cards wait for the next pass.", _MAX_CARDS
        )
    members = [_member(conversation, scheduled=since is None) for conversation in fresh[:_MAX_CARDS]]
    members.sort(key=lambda member: member.mtime, reverse=True)
    return members


def _is_past(moment: datetime, start: datetime | None, *, inclusive: bool) -> bool:
    if start is None:
        return True
    return moment >= start if inclusive else moment > start


def _window_start(since: datetime | None) -> datetime | None:
    if since is not None and since.tzinfo is None:
        since = since.replace(tzinfo=UTC)
    floor = since if since is not None else DreamRunMarker.objects.card_watermark()
    cutoff = datetime.now(tz=UTC) - timedelta(seconds=TRANSCRIPT_RETENTION_DAYS * SECONDS_PER_DAY)
    return max((moment for moment in (floor, cutoff) if moment is not None), default=None)


def _candidates(start: datetime | None, people: frozenset[str]) -> "QuerySet[DeferredQuestion]":
    cards = DeferredQuestion.objects.exclude(slack_ts="").filter(
        Q(answered_at__isnull=False) | Q(dismissed_at__isnull=False)
    )
    if start is None:
        return cards
    replied = PendingChatInjection.objects.filter(received_at__gte=start, user_id__in=people).exclude(thread_ts="")
    roots = set(replied.values_list("thread_ts", flat=True))
    return cards.filter(
        Q(answered_at__gte=start) | Q(dismissed_at__gte=start) | Q(thread_ts__in=roots) | Q(slack_ts__in=roots)
    )


def _member(conversation: CardConversation, *, scheduled: bool) -> TranscriptMember:
    card = conversation.card
    return TranscriptMember(
        path=card_member_path(card.pk),
        kind=SLACK_CARD_KIND,
        mtime=conversation.activity_at.timestamp(),
        text="\n".join(line for _, line in sorted(_events(conversation))),
        mark=CardReadMark(card.pk, conversation.activity_at) if scheduled else None,
    )


def _events(conversation: CardConversation) -> list[tuple[datetime, str]]:
    card = conversation.card
    labels = option_labels(card.options_json)
    asked = f"Card {card.pk}: {card.question} " + (
        f"Options: {', '.join(labels)}." if labels else "A written answer is asked."
    )
    events = [_turn("assistant", asked, card.created_at)]
    events += [_turn("user", reply.text, reply.received_at) for reply in conversation.replies]
    events += [_turn("assistant", answer.body, answer.dispatched_at) for answer in conversation.answers]
    typed = card.answer_text.strip()
    if card.answered_at and card.resolved_via in PERSON_RESOLUTIONS and typed and not exact_label(labels, typed):
        events.append(_turn("user", typed, card.answered_at))
    events.append(_turn("assistant", _settlement(conversation), conversation.settled_at))
    return events


def _settlement(conversation: CardConversation) -> str:
    card = conversation.card
    by = _SETTLED_BY.get(card.resolved_via, "no one") if card.answered_at else "a dismissal"
    waited = int((conversation.settled_at - card.created_at).total_seconds() // 60)
    parts = [f"Card {card.pk} was settled by {by} after waiting {waited} minutes."]
    if card.answered_at:
        parts.append("Its answer was applied." if card.applied_at else "Its answer was not applied.")
    before, after = conversation.asked_before_and_after()
    if before or after:
        parts.append(f"The same question was asked {before} time(s) before it and {after} time(s) after it.")
    return " ".join(parts)


def _turn(role: str, text: str, at: datetime) -> tuple[datetime, str]:
    return at, render_turn(role, text, at=at)


__all__ = ["PERSON_RESOLUTIONS", "CardConversation", "card_members"]
