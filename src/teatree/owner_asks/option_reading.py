import json
import logging
import re
import time
from collections.abc import Callable
from datetime import datetime

from teatree.agents.decision import UNCLEAR, Kind
from teatree.agents.decision_context import CardContext, Closed
from teatree.agents.judge import Question, judge
from teatree.agents.one_shot import OneShotError, OneShotSpec
from teatree.core.factory.report import UnreportedError
from teatree.core.modelkit.answer_text import qualified_answer
from teatree.core.modelkit.card_option import DELEGATION_REPLIES, CardOption
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.question_text import option_labels, picked_answer
from teatree.llm.credentials import CredentialError
from teatree.loop.inbound_reading import InboundIntent, InboundReader, InboundReading

logger = logging.getLogger(__name__)

# A reply this short is a plain word and stores as the bare label; a longer one keeps the admin's words after it.
PLAIN_WORD_MAX_WORDS = 3
TURN_COOLDOWN_SECONDS = 60.0
_MODEL_TIMEOUT_SECONDS = 30.0
_MAX_REPLY_CHARS = 4000
_WORD = re.compile(r"\w+(?:['\u2019]\w+)*")
_ONE_JSON_OBJECT = "Reply with ONE JSON object and nothing else:"
# Each kind words its rules once: the LLM prompt and the decision model's question both read them.
_OPTION_CARD = (
    "The owner of an autonomous software factory answered a multiple-choice card by typing a reply instead of "
    "tapping a button."
)
_NEVER_GUESS = (
    "Never guess: a reply that asks a question, hedges, names more than one option, gives some other instruction or "
    "picks none of them means no option."
)
_OPTION_RULE = (
    f"A reply that leaves the choice to the factory ({', '.join(map(repr, DELEGATION_REPLIES))}) plainly means "
    f"the option marked (recommended). {_NEVER_GUESS}"
)
_SYSTEM_PROMPT = (
    f'{_OPTION_CARD} {_ONE_JSON_OBJECT} {{"option": N}}, where N is the number of the option the reply plainly '
    f'means, or {{"option": 0}} when it means no option. {_OPTION_RULE}'
)
# The decision model reads the whole record, so it may read the reply the way the owner means it.
_OPTION_INSTRUCTIONS = (
    "Which option does the owner's reply choose? Read it the way the owner means it, using the card, the ticket, "
    "the thread and how the owner answered past cards. Choose unclear only when the reply does not point to one of "
    "the options."
)
_SETTLES_CARD = (
    "The owner of an autonomous software factory replied in the thread of a question card that has no buttons."
)
_SETTLES_CRITERIA = {
    "settled": "The reply gives the factory the answer or decision the card asks for.",
    "open": (
        "The reply is only thanks, an acknowledgement, a status remark about what the owner is doing, or anything "
        "else that leaves the question open."
    ),
}
_SETTLES_RULE = "Never guess: a reply settles the card only when it plainly does."
_SETTLES_PROMPT = (
    f'{_SETTLES_CARD} {_ONE_JSON_OBJECT} {{"answers": true}} or {{"answers": false}}. true: '
    f"{_SETTLES_CRITERIA['settled']} false: {_SETTLES_CRITERIA['open']} {_SETTLES_RULE}"
)
_SETTLES_INSTRUCTIONS = f"Does the owner's reply plainly settle the card's question? {_SETTLES_RULE}"
_NOTHING = "the turn returned nothing"
_UNUSABLE = "the answer was unusable"


class TurnCooldown:
    def __init__(self, seconds: float, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._seconds = seconds
        self._clock = clock
        self._until = 0.0

    def remaining(self) -> float:
        return max(0.0, self._until - self._clock())

    def start(self) -> None:
        self._until = self._clock() + self._seconds


turn_cooldown = TurnCooldown(TURN_COOLDOWN_SECONDS)


class OptionReadingUnavailableError(UnreportedError):
    """No reading came back: the Slack answer cycle and the answer appliers read the reply again on a later tick."""


class OptionReadingCredentialError(CredentialError, UnreportedError):
    """A refused credential under a name Sentry drops: the frames it crosses hold the reply; the log keeps the cause."""


class UnusableAnswerError(Exception):
    """The language model gave no answer, or one naming no option of the card."""


def answer_in_words(
    text: str,
    question: DeferredQuestion,
    *,
    reader: InboundReader,
    live_options: list[dict] | None,
    answers_only: bool = False,
) -> str | None:
    """With *answers_only*, a reply that names none of the card's answers is no answer, however long it is."""
    reading = reader(text)
    if reading.intent is InboundIntent.QUESTION:
        logger.info("question %s: the reply reads as a question, so it binds nothing", question.pk)
        return None
    options = CardOption.from_options(live_options or ())
    if not options:
        return _answer_without_options(text, question, reading, answers_only=answers_only)
    if (picked := _pick(text, question, options)) is not None:
        return _chosen(text, question, *picked)
    if (label := _picked(text, question)) is not None:
        logger.info("question %s: the reply leads with an option label, so it keeps the admin's words", question.pk)
        return label
    logger.warning(
        "question %s: the reply picks none of its %s options, so it stays pending", question.pk, len(options)
    )
    return None


def picked_option(text: str, question: DeferredQuestion, options: tuple[CardOption, ...]) -> CardOption | None:
    """The option *text* names, else the one a model reads it as; ``None`` when it picks none or reads as unclear."""
    if (picked := _pick(text, question, options)) is None:
        return None
    option, how = picked
    logger.info("question %s: %s option %r", question.pk, how, option.label)
    return option


def _pick(text: str, question: DeferredQuestion, options: tuple[CardOption, ...]) -> tuple[CardOption, str] | None:
    if ReplyOptions.only_a_model_reads(text, options):
        choice = _model_choice(text, question, options)
        return (options[choice - 1], "the model reads the reply as") if choice else None
    if (named := ReplyOptions.named(text, options)) is not None:
        return options[named], "the reply names"
    advised = CardOption.recommendation(options).choice
    return (advised, "the reply delegates to") if advised is not None else None


def _answer_without_options(
    text: str, question: DeferredQuestion, reading: InboundReading, *, answers_only: bool
) -> str | None:
    if answers_only:
        return _answer_label(text, question)
    if _leaves_a_card_without_options_open(text, question, reading):
        return None
    return _typed_for_its_producer(text, question)


def _leaves_a_card_without_options_open(text: str, question: DeferredQuestion, reading: InboundReading) -> bool:
    if question.audience != DeferredQuestion.Audience.ADMIN_QUESTION or question.options_json:
        return False
    if reading.needs_nothing:
        logger.info("question %s: the reply only acknowledges the card, so it binds nothing", question.pk)
        return True
    if _model_says_settled(text, question):
        return False
    logger.info("question %s: the reply leaves the card's question open, so it binds nothing", question.pk)
    return True


def _typed_for_its_producer(text: str, question: DeferredQuestion) -> str | None:
    recorded = CardOption.parse_all(question.options_json)
    if not recorded:
        return text
    if _picked(text, question) is not None or ReplyOptions.named(text, recorded) is not None:
        logger.info(
            "question %s: its options_hash does not vouch for its options, so a reply naming one is applied as typed",
            question.pk,
        )
        return text
    logger.warning(
        "question %s: its options_hash does not vouch for its options and the reply names none, so it stays pending",
        question.pk,
    )
    return None


def _chosen(text: str, question: DeferredQuestion, option: CardOption, how: str) -> str:
    logger.info("question %s: %s option %r", question.pk, how, option.label)
    if not option.label or _is_plain_word(text, option.label):
        return option.label or text
    return qualified_answer(option.label, text)


def _is_plain_word(text: str, label: str) -> bool:
    return len(_words(text)) <= PLAIN_WORD_MAX_WORDS or _words(text) == _words(label)


def _picked(text: str, question: DeferredQuestion) -> str | None:
    return picked_answer(option_labels(question.options_json), text)


def _answer_label(text: str, question: DeferredQuestion) -> str | None:
    if (label := _picked(text, question)) is None:
        logger.info("question %s: the reply names none of its answers, so it stays pending", question.pk)
    return label


def _words(text: str) -> list[str]:
    return _WORD.findall(text.casefold())


class ReplyOptions:
    """How the code reads a reply against a card's options before any model is asked."""

    @staticmethod
    def named(text: str, options: tuple[CardOption, ...]) -> int | None:
        reply = _words(text)
        labels = [_words(option.label) for option in options]
        exact = [index for index, label in enumerate(labels) if label and label == reply]
        leading = [index for index, label in enumerate(labels) if label and len(reply) == 1 and label[0] == reply[0]]
        named = exact or leading
        return named[0] if len(named) == 1 else None

    @staticmethod
    def only_a_model_reads(text: str, options: tuple[CardOption, ...]) -> bool:
        """Whether *text* names no option and leaves nothing to the advice, so only a model can tell what it picks."""
        return ReplyOptions.named(text, options) is None and not CardOption.is_delegation(text)


def option_question(
    card: DeferredQuestion, options: tuple[CardOption, ...], reply: str, *, at: datetime | None = None
) -> Question[int]:
    """Which option *reply* plainly means: its 1-based number, 0 for none or unclear."""
    reply = reply[:_MAX_REPLY_CHARS]
    numbered = _numbered(options)

    def read(raw: str | None) -> int:
        if raw is None:
            raise UnusableAnswerError(_NOTHING)
        if (choice := _parsed_choice(raw, len(options))) is None:
            raise UnusableAnswerError(_UNUSABLE)
        return choice

    closed = _option_closed(options)
    asked = f"Card question: {card.question}\nOptions:\n{_numbered(options, advised=False)}"
    return Question(
        kind=Kind.OPTION,
        prompt=f"Question: {card.question}\nOptions:\n{numbered}\nReply: {reply}",
        spec=_spec(_SYSTEM_PROMPT),
        read=read,
        model=CardContext.of(card, at).view(closed, lead=_OPTION_CARD, asked=asked, reply=reply) if closed else None,
    )


def settles_question(card: DeferredQuestion, reply: str, *, at: datetime | None = None) -> Question[bool]:
    """Whether *reply* settles a card that has no buttons."""
    reply = reply[:_MAX_REPLY_CHARS]

    def read(raw: str | None) -> bool:
        if raw is None:
            raise UnusableAnswerError(_NOTHING)
        if (settled := _parsed_settled(raw)) is None:
            raise UnusableAnswerError(_UNUSABLE)
        return settled

    closed = Closed(
        _SETTLES_INSTRUCTIONS,
        _SETTLES_CRITERIA,
        decided=lambda label: label == "settled",
        label=lambda settled: "settled" if settled else "open",
    )
    return Question(
        kind=Kind.SETTLES,
        prompt=f"Question: {card.question}\nReply: {reply}",
        spec=_spec(_SETTLES_PROMPT),
        read=read,
        model=CardContext.of(card, at).view(
            closed, lead=_SETTLES_CARD, asked=f"Card question: {card.question}", reply=reply
        ),
    )


def _option_closed(options: tuple[CardOption, ...]) -> Closed[int] | None:
    labels = [option.label for option in options]
    if not all(labels) or len(set(labels)) != len(labels) or UNCLEAR in labels:
        return None
    return Closed(
        _OPTION_INSTRUCTIONS,
        {option.label: option.description for option in options},
        decided=lambda label: labels.index(label) + 1,
        label=lambda choice: labels[choice - 1] if choice else UNCLEAR,
    )


def _numbered(options: tuple[CardOption, ...], *, advised: bool = True) -> str:
    return "\n".join(
        f"{number}. {option.label} - {_described(option, advised=advised)}" for number, option in enumerate(options, 1)
    )


def _described(option: CardOption, *, advised: bool) -> str:
    return f"{option.description}{' (recommended)' if advised and option.recommended else ''}"


def _spec(system_prompt: str) -> OneShotSpec:
    return OneShotSpec(system_prompt=system_prompt, tier="balanced", timeout_seconds=_MODEL_TIMEOUT_SECONDS)


def _model_choice(text: str, question: DeferredQuestion, options: tuple[CardOption, ...]) -> int:
    return _model_turn(question, option_question(question, options, text))


def _model_says_settled(text: str, question: DeferredQuestion) -> bool:
    return _model_turn(question, settles_question(question, text))


def _model_turn[T](question: DeferredQuestion, asked: Question[T]) -> T:
    if waiting := turn_cooldown.remaining():
        msg = f"question {question.pk}: a turn failed just now, so the next waits {waiting:.0f} s"
        raise OptionReadingUnavailableError(msg)
    try:
        return judge(asked).value
    except UnusableAnswerError as unusable:
        raise _unavailable(question, str(unusable)) from unusable
    except CredentialError as refused:
        raise OptionReadingCredentialError(str(refused)) from refused
    except OneShotError as failure:
        if failure.kind in {"authentication_failed", "billing_error"}:
            raise OptionReadingCredentialError(str(failure)) from failure
        raise _unavailable(question, "the turn failed", failure) from failure
    except Exception as failure:
        raise _unavailable(question, "the turn raised", failure) from failure


def _unavailable(
    question: DeferredQuestion, reason: str, failure: Exception | None = None
) -> OptionReadingUnavailableError:
    turn_cooldown.start()
    logger.warning("question %s: the option reading failed: %s", question.pk, reason, exc_info=failure)
    return OptionReadingUnavailableError(f"question {question.pk}: the option reading failed: {reason}")


def _payload(raw: str) -> dict:
    try:
        payload = json.loads(raw[raw.find("{") : raw.rfind("}") + 1])
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _parsed_choice(raw: str, option_count: int) -> int | None:
    choice = _payload(raw).get("option")
    in_range = isinstance(choice, int) and not isinstance(choice, bool) and 0 <= choice <= option_count
    return choice if in_range else None


def _parsed_settled(raw: str) -> bool | None:
    settled = _payload(raw).get("answers")
    return settled if isinstance(settled, bool) else None
