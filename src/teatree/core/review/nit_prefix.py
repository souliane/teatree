"""Posted review findings use the literal `Nit:` prefix or plain text."""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Self

from teatree.core.review.severity_words import BLOCKER, BLOCKER_LABELS, LOW, NIT, SEVERITY_WORDS

NIT_COMMENT_PREFIX = "Nit: "


def _alternation(words: Iterable[str]) -> str:
    return "|".join(re.escape(word) for word in sorted(words, key=lambda word: (-len(word), word)))


_LABEL = re.compile(
    rf"^\s*(?P<open>[*_]+)?\s*(?P<word>(?P<isnit>{re.escape(NIT)})|{_alternation(SEVERITY_WORDS - {NIT})})\b"
    r"(?P<shut>[*_]*)\s*(?:\((?P<paren>[^)]*)\)|\[(?P<bracket>[^\]]*)\])?\s*(?P<late_shut>[*_]*)\s*"
    r"(?P<sep>[:.\-\u2013\u2014])(?=(?P<after>[\s\S]?))(?(open)[*_]*|(?:[*_]+(?=\s|$))?)\s*"
    r"(?(isnit)(?:\((?P<qualifier>[^)]*)\)\s+)?)",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class _Labelled:
    word: str
    scopes: tuple[str, ...]
    text: str

    @classmethod
    def of(cls, body: str) -> Self:
        word, scopes = "", dict[str, str]()
        while match := _label(body):
            word = word or match["word"].casefold()
            for scope in (match["paren"] or match["bracket"] or "", match["qualifier"] or ""):
                if (scope := scope.strip()) and not _label(f"{scope}:"):
                    scopes.setdefault(scope.casefold(), scope)
            body = body[match.end() :]
        return cls(word, tuple(scopes.values()), body.strip())


def _label(body: str) -> re.Match[str] | None:
    match = _LABEL.match(body)
    return match if match is not None and _separates(match) else None


def _separates(match: re.Match[str]) -> bool:
    """A separator glued to the next word is text, but `:` after a nit or blocker label or before emphasis is not."""
    after = match["after"]
    if not after or after.isspace():
        return True
    word = match["word"].casefold()
    closed = bool(match["open"]) and bool(match["shut"] or match["late_shut"] or after in "*_")
    if match["sep"] == ":" and (after in "*_" or closed or word == NIT or word in BLOCKER_LABELS):
        return True
    return (word == NIT and closed) or (word in BLOCKER_LABELS and (closed or after.isupper()))


def label_of(body: str) -> str:
    return match["word"].casefold() if (match := _label(body)) else ""


def label_class(body: str) -> str:
    """``"nit"`` for a nit or another low-severity label, ``"blocker"`` for a blocker label, else ``""``."""
    word = label_of(body)
    return NIT if word in LOW else BLOCKER if word in BLOCKER_LABELS else ""


def is_nit_comment(body: str) -> bool:
    return label_of(body) == NIT


def nit_comment(summary: str) -> str:
    return f"{NIT_COMMENT_PREFIX}{plain_comment(summary)}"


def plain_comment(summary: str) -> str:
    """*summary* without its labels; each qualifier that is not itself a severity stays in front, as a scope."""
    labelled = _Labelled.of(summary)
    return "".join(f"({scope}) " for scope in labelled.scopes) + labelled.text


def normalised_label(body: str) -> str:
    if is_nit_comment(body):
        return nit_comment(body)
    return plain_comment(body) if _label(body) else body


def said_words(body: str) -> str:
    """What *body* says as a review posts it, without the `Nit:` prefix; a scope qualifier stays."""
    return normalised_label(body).removeprefix(NIT_COMMENT_PREFIX)
