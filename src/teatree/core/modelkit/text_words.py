"""The words of a text, and which of them name its subject."""

import re
from collections.abc import Iterable

_WORDS = re.compile(r"\w+")
#: Words every kind of text uses: sharing them says nothing about what two texts are about.
GENERIC_STOP_WORDS = frozenset(
    {
        "about",
        "again",
        "always",
        "never",
        "should",
        "their",
        "there",
        "these",
        "those",
        "which",
        "while",
        "would",
    }
)


def words_in(text: str) -> set[str]:
    return set(_WORDS.findall(text.casefold()))


def distinctive_words(words: Iterable[str], *, min_length: int, stop: frozenset[str] = frozenset()) -> set[str]:
    """The *words* naming a subject: a letter first, *min_length* or longer, none of the generic or *stop* words."""
    return {
        word
        for word in words
        if len(word) >= min_length and word[0].isalpha() and word not in GENERIC_STOP_WORDS and word not in stop
    }
