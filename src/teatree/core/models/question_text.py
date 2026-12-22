"""Pure normalization for deferred questions."""

import hashlib
import json
import re
from collections.abc import Sequence

from teatree.core.modelkit.answer_text import option_label, qualified_answer
from teatree.types import RawAPIDict

PUSH_GATES_PREFIX = "push-gates:"
PUSH_WITHOUT_CHECKS = "Push it without the checks"
BUTTON_ANSWER_NOTE = "button"
DIRECT_OPTION_ANSWER_NOTE = "direct option"
OPTION_NUMBER_RE = re.compile(r"^\s*([1-9][0-9]*)\s*$")

# Require a separator so ``#12abc`` cannot answer question 12 with "abc".
_ID_PREFIX_RE = re.compile(r"^\s*#(\d+)(?:[\s:.,\-]+(.*))?$", re.DOTALL)
_WHITESPACE_RE = re.compile(r"\s+")
FOLDED_INTO = "folded_into"


def question_fingerprint(text: str) -> str:
    """Collapse cosmetically different question text to one deduplication marker."""
    normalized = _WHITESPACE_RE.sub(" ", text.strip().lower())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:32]


def needs_input_marker(ticket_id: int | None, reason: str) -> str:
    """The marker a headless stop's card is recorded under: its ticket and the fingerprint of what it asks."""
    return f"needs-input:{ticket_id}:{question_fingerprint(reason)}"


def options_digest(options: Sequence[object]) -> str:
    """The identity of an option set — what a digit reply is checked against before it maps to a label."""
    return hashlib.sha256(json.dumps(options, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def recorded_options(text: str) -> list[RawAPIDict] | None:
    if not text:
        return None
    try:
        options = json.loads(text)
    except (ValueError, TypeError):
        return None
    return options if isinstance(options, list) else None


def option_labels(options_json: str) -> list[str]:
    return [
        label
        for option in recorded_options(options_json) or []
        if isinstance(option, dict) and (label := str(option.get("label", "")))
    ]


def live_options(text: str, expected_hash: str) -> list[RawAPIDict] | None:
    options = recorded_options(text)
    return options if options is not None and options_digest(options) == expected_hash else None


def addressed_question(text: str) -> tuple[int, str] | None:
    """The ``(question id, answer body)`` of a ``#<id>``-prefixed reply, else ``None``.

    An addressed reply that names a stale or unknown id binds nothing rather
    than falling through — the owner said which question they meant, and
    inferring a different one from a typo is the wrong-apply this ladder exists
    to remove.
    """
    match = _ID_PREFIX_RE.match(text)
    return None if match is None else (int(match.group(1)), (match.group(2) or "").strip())


def label_leads(label: str) -> tuple[str, ...]:
    """What a typed reply may lead with to pick *label*: the whole label, or its words before the first comma."""
    whole = " ".join(label.casefold().split())
    return tuple(dict.fromkeys((whole, whole.split(",", maxsplit=1)[0].strip())))


def exact_label(labels: Sequence[str], answer: str) -> str | None:
    """The label in *labels* that *answer* spells alone, whatever its case."""
    spelled = answer.strip().casefold()
    return next((label for label in labels if label.casefold() == spelled), None)


def _label_then_colon(labels: Sequence[str], answer: str) -> tuple[str, str] | None:
    head, colon, words = answer.strip().partition(":")
    if not colon:
        return None
    said = " ".join(head.casefold().split())
    return next(((label, words) for label in labels if said in label_leads(label)), None)


def picked_answer(labels: Sequence[str], answer: str) -> str | None:
    """The answer to store for a reply that picks one of *labels*, or ``None`` when it picks none.

    That is the label spelled alone, or the label with the admin's words after it: typed after ``label:`` (or the
    label's words before its first comma and a colon), or on the lines after a first line that is the label.
    """
    if (label := exact_label(labels, answer)) is not None:
        return label
    if (leading := _label_then_colon(labels, answer)) is not None:
        label, words = leading
        return qualified_answer(label, words) if words.strip() else label
    return answer.strip() if exact_label(labels, option_label(answer)) is not None else None
