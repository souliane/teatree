"""Plain text for a question card, which refuses identifiers, paths and run-on sentences."""

import re
from dataclasses import replace
from itertools import starmap

from teatree.core.modelkit.question_card import (
    LABELLED_LINK,
    MAX_SENTENCE_CHARS,
    SLACK_MARKUP,
    URL,
    QuestionCard,
    internal_shorthand,
)

_BACKTICKED = re.compile(r"`([^`]*)`")
_PATH = re.compile(r"(?:[\w.-]+/)+([\w-]+)(?:\.\w+)?")
_FLAG = re.compile(r"(?<![\w-])--([A-Za-z][\w-]*)")
_SENTENCE_STOPS = re.compile(r"[.!?]")
_EMPTY_BRACKETS = re.compile(r"\(\s*[,;]?\s*\)|\[\s*[,;]?\s*\]")
_SPACE_BEFORE_PUNCTUATION = re.compile(r"\s+([,;:)])")
_PIECE_END = re.compile(r"[.!?][\"')\]]*(?=\s)|(?=\n)")
ELLIPSIS = "\u2026"
_LINK_OR_UNDERSCORE = re.compile(rf"({URL.pattern})|_")


def _without_shorthand(text: str) -> str:
    for token in internal_shorthand(text):
        text = text.replace(token, "")
    return text


def identifiers_as_words(text: str) -> str:
    """*text* with every underscore read as a space, except inside a link."""
    return _LINK_OR_UNDERSCORE.sub(lambda match: match.group(1) or " ", text)


def one_sentence(text: str) -> str:
    """One plain sentence: words for identifiers, no id, path or reference, no inner full stop, one line."""
    plain = _without_shorthand(identifiers_as_words(text))
    plain = _EMPTY_BRACKETS.sub("", _SENTENCE_STOPS.sub(";", plain))
    plain = _SPACE_BEFORE_PUNCTUATION.sub(r"\1", " ".join(plain.split()))
    return plain.rstrip(" ;,:(") + "."


def plain_words(text: str) -> str:
    """:func:`one_sentence` of *text* with its code kept as words: a backticked name, a path's file name, a flag."""
    return one_sentence(_FLAG.sub(r"\1", _PATH.sub(r"\1", _BACKTICKED.sub(r"\1", text))))


def shown_title(title: str) -> str:
    """*title* on one line with no Slack link characters, in full: Slack's own limits are the only cap."""
    return " ".join(SLACK_MARKUP.sub(" ", title).split())


def first_sentence(text: str, *, keep_stop: bool = False) -> str:
    text = text.strip()
    if stop := _PIECE_END.search(text):
        sentence = text[: stop.end()].rstrip()
        return sentence if keep_stop else sentence.removesuffix(".")
    return text


def in_pieces(text: str, limit: int) -> list[str]:
    """*text* whole, in pieces of at most *limit* characters that end at a sentence, else at a word."""
    pieces: list[str] = []
    rest = text
    while len(rest) > limit:
        head = rest[: limit + 1]
        ends = [match.end() for match in _PIECE_END.finditer(head) if 0 < match.end() <= limit]
        cut = ends[-1] if ends else max(head.rfind(" "), head.rfind("\n"))
        cut = cut if cut > 0 else limit
        pieces.append(rest[:cut].rstrip())
        rest = rest[cut:].lstrip()
    return [*pieces, rest] if rest else pieces


def shortened(text: str, limit: int, *, whole_at: str) -> str:
    """*text* on one line, whole; cut at a sentence or word with an ellipsis only when *whole_at* links it whole."""
    line = " ".join(text.split())
    if not whole_at or len(line) <= limit:
        return line
    return f"{in_pieces(line, limit - len(ELLIPSIS))[0].rstrip(' ,;:-')}{ELLIPSIS}"


def _fitted_sentence(sentence: str, reference: str) -> str:
    read = LABELLED_LINK.sub(r"\1", sentence.strip())
    if len(read) <= MAX_SENTENCE_CHARS or "\n" in read or "<" in read or read.endswith(("...", ELLIPSIS)):
        return sentence
    return f"The full {reference} is in the accompanying text."


def fitted_card(card: QuestionCard) -> QuestionCard:
    """Keep long findings whole beside short references, without hiding malformed input."""
    sentences = (card.why, card.blocker, card.if_unanswered, *card.checked)
    references = ("reason for this question", "reason this decision needs you", "plan until you answer")
    references += ("result of this check",) * len(card.checked)
    fitted = tuple(starmap(_fitted_sentence, zip(sentences, references, strict=True)))
    if fitted == sentences:
        return card
    whole = "\n\n".join(old for old, new in zip(sentences, fitted, strict=True) if old != new)
    why, blocker, if_unanswered, *checked = fitted
    return replace(
        card,
        why=why,
        blocker=blocker,
        if_unanswered=if_unanswered,
        checked=tuple(checked),
        exhibit="\n\n".join(text for text in (card.exhibit, whole) if text),
    )
