"""Clause-scoped negation of a reply: which of a clause's words sit after a negator in it."""

import re

NEGATORS = frozenset({"no", "not", "never", "cannot", "without"})
_CLAUSE_END = re.compile(r"[,;:.!?]")
_WORD = re.compile(r"[a-z]+(?:'[a-z]+)*")


def negates(word: str) -> bool:
    return word in NEGATORS or word.endswith("n't")


def normalize_apostrophes(text: str) -> str:
    return text.replace("\u2019", "'")


def clause_texts(text: str) -> list[str]:
    return _CLAUSE_END.split(normalize_apostrophes(text).lower())


def negator_offset(clause: str, *, additional: frozenset[str]) -> int:
    """Character offset of the first negator in a normalized clause, or its length."""
    return next(
        (word.start() for word in _WORD.finditer(clause) if negates(word[0]) or word[0] in additional), len(clause)
    )


def clauses(text: str) -> list[list[str]]:
    """The words of each clause of *text*, lower-cased, with a curly apostrophe read as a straight one."""
    return [_WORD.findall(clause) for clause in clause_texts(text)]


def negation_start(words: list[str]) -> int:
    """Where a clause's negation starts: the index of its first negator, or the clause's length when it has none."""
    return next((index for index, word in enumerate(words) if negates(word)), len(words))
