"""The owner-question message: the approved card layout as plain text and as Slack blocks.

One layout feeds both, so the text a row was checked as is the text it is sent as; an old row goes through it too.
"""

import datetime as dt
import logging
import re
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from django.db.models import Max
from django.utils import timezone

from teatree.core.modelkit.card_composition import WORDED_KEY
from teatree.core.modelkit.plain_sentence import first_sentence, in_pieces, shown_title
from teatree.core.modelkit.question_card import (
    QUOTE_PREFIX,
    SLACK_SECTION_CHARS,
    CardOption,
    CardView,
    QuestionCard,
    layout,
    option_row,
    plain_text,
    shown_problems,
)
from teatree.core.modelkit.reask_cadence import first_posted_at
from teatree.core.models import RoundMetric, Task, TaskAttempt
from teatree.core.models.deferred_question import STEP_TASK_KEY, DeferredQuestion
from teatree.core.publishing.slack_blocks import context, section
from teatree.types import AdminCardKind, RawAPIDict, question_card_kind

if TYPE_CHECKING:
    from teatree.core.backend_protocols import MessagingBackend

logger = logging.getLogger(__name__)

_LEGACY_CONSEQUENCE = "I record this as your answer."
_HOURS_UNTIL_DAYS = 48
_SECONDS_PER_HOUR = 3600
_HOURS_PER_DAY = 24
WITHHELD_LINE = "I will ask this again in plain words."
ALREADY_ANSWERED = "Already answered: "
NO_LONGER_NEEDED = "This question no longer needs an answer."
#: Stamped on a row once its posted card was edited in place, which always leaves it without buttons.
REPLACED_KEY = "card_replaced_at"
STEP_PREFIX = "Step: "
#: Every option button's action id starts with this, so a tap names the option by its number.
OPTION_ACTION_PREFIX = "owner-question-option-"
_TRAILING_CUT = re.compile(r"(?:\.\.\.|\u2026|[\s,;:-])+$")


@dataclass(frozen=True, slots=True)
class CardMessage:
    """What a Slack post or update carries: the fallback text and the blocks that show the same lines."""

    text: str
    blocks: list[RawAPIDict]


def owner_question_text(row: DeferredQuestion) -> str:
    """The question as the owner reads it: the model's wording once the composer has worded the card."""
    return str(row.evidence.get(WORDED_KEY) or row.question)


@dataclass(frozen=True, slots=True)
class CardStep:
    """The step line of a card: which phase, round and attempt of which task, and why that task exists."""

    row: DeferredQuestion

    def task(self) -> Task | None:
        """The task the card parks, else the one its producer named for the step line."""
        row = self.row
        if row.parked_task_id is not None:
            return row.parked_task
        stamped = row.evidence.get(STEP_TASK_KEY) if isinstance(row.evidence, dict) else None
        return Task.objects.filter(pk=stamped).first() if isinstance(stamped, int) else None

    def line(self) -> str:
        task = self.task()
        if task is None:
            return ""
        phase = _clause(task.phase.replace("_", " ")) or "no phase"
        rounds = RoundMetric.objects.filter(kind=RoundMetric.Kind.REVIEW, ticket_id=task.ticket_id)
        review_round = rounds.aggregate(latest=Max("round_number"))["latest"]
        attempts = TaskAttempt.objects.filter(task=task)
        count = attempts.count()
        where = f"{phase}, round {review_round}" if review_round else phase
        tried = f"attempt {count}" if count else "not started yet"
        link = attempts.exclude(launch_url="").order_by("-pk").values_list("launch_url", flat=True).first() or ""
        subject = _clause(task.subject)
        label = subject if " " in subject else f"the {phase} run"
        named = f"<{link}|{label}>" if link.startswith(("https://", "http://")) else label
        first_line = next((line for line in task.execution_reason.splitlines() if line.strip()), "")
        why = _clause(first_sentence(first_line)) or "not recorded"
        return f"{STEP_PREFIX}{where} ({tried}) \u00b7 Task: {named} \u00b7 Why: {why}"


def _clause(text: str) -> str:
    """*text* on one line with no link characters and no trailing ellipsis, which the egress reads as a cut."""
    return _TRAILING_CUT.sub("", shown_title(text))


def _view(row: DeferredQuestion) -> CardView:
    card = QuestionCard.from_row(row.evidence, row.options_json)
    kind = question_card_kind(row)
    words, step = (kind.words if kind is not None else ""), CardStep(row).line()
    if card is not None:
        view = replace(card.view(owner_question_text(row), ref=row.pk), kind=words, step=step)
        if card.about is not None and not card.about.url:
            view = replace(view, about=card.about.line())
        grilled = card.about.url if kind is AdminCardKind.PLANNING and card.about is not None else ""
        return replace(view, about=f"Grilling <{grilled}>") if grilled else view
    options = tuple(
        replace(option, description=option.description or _LEGACY_CONSEQUENCE)
        for option in CardOption.parse_all(row.options_json)
    )
    question = re.sub(r"\n{3,}", "\n\n", row.question.strip())
    return CardView(question, "", options, "", row.pk, kind=words, step=step)


def _sections(text: str, prefix: str = "") -> list[RawAPIDict]:
    """*text* whole, in as many sections as Slack's section limit needs, each piece led by *prefix*."""
    return [section(f"{prefix}{piece}") for piece in in_pieces(text, SLACK_SECTION_CHARS - len(prefix))]


def _option(option: CardOption, index: int) -> RawAPIDict:
    """One option on one row: what it does as the text, its button beside it (a section accessory)."""
    button: RawAPIDict = {
        "type": "button",
        "text": {"type": "plain_text", "text": option.label},
        "action_id": f"{OPTION_ACTION_PREFIX}{index}",
        "value": str(index),
    }
    if option.recommended:
        button["style"] = "primary"
    return {**section(option_row(option)), "accessory": button}


def _head(view: CardView) -> list[RawAPIDict]:
    heading = f"*{view.question}*" + (f"\n{view.why}" if view.why else "")
    quoted = _sections(view.quoted, QUOTE_PREFIX) if view.quoted else []
    checked = _sections("\n".join(view.checked_lines())) if view.checked else []
    return [*_sections("\n".join(view.head_lines())), *_sections(heading), *quoted, *checked]


def render_text(row: DeferredQuestion) -> str:
    return plain_text(_view(row))


def render_blocks(row: DeferredQuestion) -> list[RawAPIDict]:
    """The card as Block Kit: one row per option, its text beside its button, then the links it knows."""
    view = _view(row)
    blocks = [*_head(view), *(_option(option, index) for index, option in enumerate(view.options, 1))]
    tail = layout(view)[-1] if not view.options or view.links_line() or view.if_unanswered else []
    return [*blocks, *map(context, tail)]


def shown_problems_for(row: DeferredQuestion) -> list[str]:
    """Everything wrong with *row* as the owner would read it — the check every owner send passes."""
    return shown_problems(_view(row))


def answered_line(row: DeferredQuestion) -> str:
    """How an answered card closes: the option chosen with its consequence, or the owner's own words."""
    answer = row.answer_text.strip()
    for option in _view(row).options:
        if option.label == answer:
            return f"You chose: {option.label} - {option.description}" if option.description else f"You chose: {answer}"
    return f"You answered: {answer}"


def closed_message(row: DeferredQuestion, line: str) -> CardMessage:
    """The card with its options and reply line replaced by *line*; the question, quote and ref stay."""
    view = _view(row)
    return CardMessage(plain_text(view, closing=line), [*_head(view), *_sections(line)])


def withheld_message() -> CardMessage:
    return CardMessage(WITHHELD_LINE, [context(WITHHELD_LINE)])


def replace_root(row: DeferredQuestion, message: CardMessage, backend: "MessagingBackend") -> None:
    """Edit the posted card of *row* in place; a failed edit is logged and never undoes what was recorded."""
    if not (row.slack_channel and row.slack_ts):
        return
    try:
        backend.update_message(channel=row.slack_channel, ts=row.slack_ts, text=message.text, blocks=message.blocks)
    except Exception:
        logger.warning("Could not edit the posted card of question %s", row.pk, exc_info=True)
        return
    stored = DeferredQuestion.objects.filter(pk=row.pk).values_list("evidence", flat=True).first()
    evidence = dict(stored) if isinstance(stored, dict) else {}
    replaced = {**evidence, REPLACED_KEY: timezone.now().isoformat(timespec="seconds")}
    DeferredQuestion.objects.filter(pk=row.pk).update(evidence=replaced)


def age_phrase(age: dt.timedelta) -> str:
    hours = int(age.total_seconds() // _SECONDS_PER_HOUR)
    if hours < 1:
        return "less than an hour ago"
    if hours < _HOURS_UNTIL_DAYS:
        return f"{hours} hour{'s' if hours != 1 else ''} ago"
    return f"{hours // _HOURS_PER_DAY} days ago"


def _asked_at(row: DeferredQuestion) -> dt.datetime:
    return first_posted_at(row.slack_ts, row.created_at)


def bump_text(row: DeferredQuestion, *, now: dt.datetime) -> str:
    """The re-ping posted into the question's own thread: how long it has waited and how to answer."""
    view = _view(row)
    if view.action:
        way = "Tap an option above."
    else:
        way = "Tap an option above, or reply here." if view.options else "Reply here."
    return f"Still waiting for your decision; I asked {age_phrase(now - _asked_at(row))}. {way}"
