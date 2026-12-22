"""What one inbound owner message MEANS — resolved by the model, not by a regex.

The question the loop needs answered is: *is this a question to answer, an instruction
implying work, a correction, an FYI, or noise?* A keyword table cannot tell "the date
rounding is still wrong" (an instruction, in the indicative) from "the date rounding was
wrong" (an FYI about something already fixed).

So the reading is a model turn: ONE clean-room, tool-free call through the
closed-choice entry point :func:`~teatree.agents.judge.judge`, returning a small
JSON object. The turn costs a few hundred tokens and runs once per logical turn,
bounded by the cycle's own batch size. With the ``decision_model`` setting at
``yes`` the self-hosted decision model may read a message that needs nothing or
asks what the factory's records answer; a message that implies work always gets
the language model, which alone writes the work summary.

**The heuristic is the FALLBACK, not the primary.** When the model turn cannot run (no
harness, a timeout, a provider error) or answers unparseably, :func:`read_inbound` falls
back to the keyword classifier and marks the reading :attr:`ReadingSource.HEURISTIC`.
The fallback is fail-safe — anything it cannot confidently place as noise or a state
question becomes work — because a missed instruction costs the owner's time while a
spurious one costs tokens.

An emoji-only message is read the same way: the owner answering a thread with
👍 / ❌ is giving an approval or a rejection, not sending noise, and the model
resolves which. The heuristic fallback cannot, and treats a bare emoji as noise.
"""

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum

from teatree.agents.decision import Kind, Writer
from teatree.agents.decision_context import Closed, text_view
from teatree.agents.judge import Ask, Question, judge
from teatree.agents.one_shot_spec import OneShotSpec
from teatree.loop.inbound_classifier import AnswerRoute, classify

logger = logging.getLogger(__name__)


class InboundIntent(StrEnum):
    """What the owner is doing with this message."""

    QUESTION = "question"
    INSTRUCTION = "instruction"
    CORRECTION = "correction"
    FYI = "fyi"
    NOISE = "noise"


class ReadingSource(StrEnum):
    """Which reader produced the verdict — the model, or the keyword fallback."""

    MODEL = "model"
    DECISION_MODEL = "decision_model"
    HEURISTIC = "heuristic"


#: Intents that mean "something must be done". A CORRECTION is included on
#: purpose: the owner saying the factory got something wrong is an instruction
#: to fix it, and treating it as commentary is how a correction gets acked and
#: dropped.
_WORK_INTENTS: frozenset[InboundIntent] = frozenset({InboundIntent.INSTRUCTION, InboundIntent.CORRECTION})


@dataclass(frozen=True, slots=True)
class InboundReading:
    """One message's resolved meaning.

    ``answerable`` is meaningful only for :attr:`InboundIntent.QUESTION` and
    means "answerable from teatree's own recorded state, with no investigation".
    ``work_summary`` is the imperative one-liner a dispatched task is named and
    deduplicated by — it is the interpreted request, so two differently-worded
    reports of the same problem collapse onto one lane.
    """

    intent: InboundIntent
    answerable: bool
    work_summary: str
    source: ReadingSource
    rationale: str = ""

    @property
    def implies_work(self) -> bool:
        """Whether this message needs a lane, rather than a reply or nothing.

        A question teatree cannot answer from its own state implies work too —
        answering it requires someone to go and look, which is the same lane.
        """
        if self.intent in _WORK_INTENTS:
            return True
        return self.intent is InboundIntent.QUESTION and not self.answerable

    @property
    def needs_nothing(self) -> bool:
        """Whether the honest response is a reaction and no further action."""
        return self.intent in {InboundIntent.FYI, InboundIntent.NOISE}


#: The reader seam. The cycle and the reply scanner both take one, so a caller
#: can supply a deterministic reading without a model.
type InboundReader = Callable[[str], InboundReading]


def memoized_reader(reader: InboundReader) -> InboundReader:
    """One reading per text for the binder and router within a single unit."""
    cache: dict[str, InboundReading] = {}

    def read(text: str) -> InboundReading:
        if text not in cache:
            cache[text] = reader(text)
        return cache[text]

    return read


_ANSWERABLE = "answerable_question"
# Each intent is worded once: the LLM prompt and the decision model's question both read this table.
_INTENT_CRITERIA = {
    _ANSWERABLE: "It asks for information the factory can answer from its own records (what it is working on, "
    "which pull requests are open, what is blocked) with no investigation.",
    InboundIntent.QUESTION: "It asks for information someone has to go and look for.",
    InboundIntent.INSTRUCTION: "It asks for work, also in the indicative ('X is still wrong').",
    InboundIntent.CORRECTION: "It says the factory did something wrong, which means fixing it.",
    InboundIntent.FYI: "It is information with nothing to do.",
    InboundIntent.NOISE: "It is a bare thanks or acknowledgement.",
}
_EMOJI_RULE = (
    "A message that is only an emoji is an approval, a rejection or an answer: read it by what it approves or "
    "rejects, and never as noise unless it is purely celebratory."
)
_SYSTEM_PROMPT = (
    "You classify one inbound Slack message sent by the owner of an autonomous "
    "software factory to the factory itself. Reply with ONE JSON object and nothing "
    "else, with keys:\n"
    '  "intent": "question" for a question or an answerable_question, else one of "instruction", "correction", '
    '"fyi", "noise"\n'
    '  "answerable": true only for an answerable_question\n'
    '  "work_summary": when something must be done, an imperative one-line summary of '
    "the work, normalised so two differently-worded reports of the same problem produce "
    'the SAME summary; otherwise ""\n'
    '  "rationale": at most one short sentence.\n'
    "Definitions:\n" + "".join(f"  {label}: {meaning}\n" for label, meaning in _INTENT_CRITERIA.items()) + _EMOJI_RULE
)
_INTENT_INSTRUCTIONS = f"What kind of message is it? {_EMOJI_RULE}"

_TIMEOUT_SECONDS = 45.0
#: Bound on what is sent to the model. A pasted log is context, not a longer question.
_MAX_PROMPT_CHARS = 4000


def read_inbound(text: str, *, one_shot: Ask | None = None) -> InboundReading:
    """Resolve *text* to an :class:`InboundReading`; model first, heuristic on failure.

    Never raises: every failure of the model turn, including a refused credential, degrades to the heuristic
    reading. This is a routing decision on the owner's own DM surface; an unroutable message must still be routed
    somewhere, and the heuristic's fail-safe direction (ambiguous => work) is the safe somewhere.
    """
    stripped = text.strip()
    if not stripped:
        return InboundReading(
            intent=InboundIntent.NOISE,
            answerable=False,
            work_summary="",
            source=ReadingSource.HEURISTIC,
            rationale="empty message",
        )
    try:
        # The reader is handed a reply's words without its sender, so they are never sent outside.
        return judge(intent_question(stripped, writer=Writer.OTHERS), ask=one_shot).value
    except Exception as exc:  # noqa: BLE001 — a routing decision never fails; it falls back
        logger.warning("Inbound reading turn failed; falling back to the heuristic: %s", exc)
        return _heuristic_reading(stripped)


def intent_question(text: str, *, writer: Writer) -> Question[InboundReading]:
    """What one message means; an unusable answer reads as the heuristic's reading."""
    message = text[:_MAX_PROMPT_CHARS]
    return Question(
        kind=Kind.INTENT,
        prompt=message,
        spec=OneShotSpec(system_prompt=_SYSTEM_PROMPT, tier="balanced", timeout_seconds=_TIMEOUT_SECONDS),
        read=lambda raw: _parse(raw) or _heuristic_reading(text),
        best_effort=True,
        model=text_view(
            Closed(_INTENT_INSTRUCTIONS, _INTENT_CRITERIA, decided=_decided_reading, label=_intent_label),
            lead="The owner of an autonomous software factory sent the factory this message:",
            text=message,
            writer=writer,
        ),
    )


def _decided_reading(label: str) -> InboundReading | None:
    """Only a reading that needs no work summary: the decision model writes no text."""
    if label == _ANSWERABLE:
        intent, answerable = InboundIntent.QUESTION, True
    elif label in {InboundIntent.FYI, InboundIntent.NOISE}:
        intent, answerable = InboundIntent(label), False
    else:
        return None
    return InboundReading(intent, answerable, work_summary="", source=ReadingSource.DECISION_MODEL)


def _intent_label(reading: InboundReading) -> str | None:
    if reading.source is ReadingSource.HEURISTIC:
        return None
    return _ANSWERABLE if reading.intent is InboundIntent.QUESTION and reading.answerable else reading.intent.value


def default_reader() -> InboundReader:
    return read_inbound


def _parse(raw: str | None) -> InboundReading | None:
    """The model's JSON as an :class:`InboundReading`, or ``None`` when unusable."""
    if not raw:
        return None
    payload = _loads_object(raw)
    if payload is None:
        return None
    intent = _as_intent(payload.get("intent"))
    if intent is None:
        return None
    answerable = payload.get("answerable") is True and intent is InboundIntent.QUESTION
    return InboundReading(
        intent=intent,
        answerable=answerable,
        work_summary=_as_text(payload.get("work_summary"))[:500],
        source=ReadingSource.MODEL,
        rationale=_as_text(payload.get("rationale"))[:500],
    )


def _loads_object(raw: str) -> dict | None:
    """Parse *raw* as a JSON object, tolerating prose around it.

    A cheap-tier turn sometimes wraps its object in a fenced block or a sentence.
    Slicing to the outermost braces recovers the object; anything that still does
    not parse to a mapping is unusable and falls back.
    """
    start = raw.find("{")
    end = raw.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        parsed = json.loads(raw[start : end + 1])
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _as_intent(value: object) -> InboundIntent | None:
    if not isinstance(value, str):
        return None
    try:
        return InboundIntent(value.strip().lower())
    except ValueError:
        return None


def _as_text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _heuristic_reading(text: str) -> InboundReading:
    """The keyword classifier's verdict, widened to an :class:`InboundReading`.

    Preserves the original fail-safe direction. ``NEEDS_WORK`` splits on the
    presence of a question mark only — that is all the keyword layer can tell —
    and both halves imply work, so the split changes how the message is
    described, never whether it is acted on.
    """
    route = classify(text)
    if route is AnswerRoute.ACK_ONLY:
        return InboundReading(
            intent=InboundIntent.NOISE,
            answerable=False,
            work_summary="",
            source=ReadingSource.HEURISTIC,
            rationale="keyword fallback: acknowledgement",
        )
    if route is AnswerRoute.SIMPLE:
        return InboundReading(
            intent=InboundIntent.QUESTION,
            answerable=True,
            work_summary="",
            source=ReadingSource.HEURISTIC,
            rationale="keyword fallback: state question",
        )
    intent = InboundIntent.QUESTION if "?" in text else InboundIntent.INSTRUCTION
    return InboundReading(
        intent=intent,
        answerable=False,
        work_summary=text[:200],
        source=ReadingSource.HEURISTIC,
        rationale="keyword fallback: needs work",
    )


__all__ = ["InboundIntent", "InboundReader", "InboundReading", "ReadingSource", "intent_question", "read_inbound"]
