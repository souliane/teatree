import sys
from collections.abc import Iterable

STDIN = "-"
TEXT_SHORT_FLAGS = frozenset({"-m"})
EMPTY_STDIN = "'-' reads the text from standard input, and standard input was empty: pipe the text in."

_ATTACHED_SHORT = frozenset(f"{flag}{STDIN}" for flag in TEXT_SHORT_FLAGS)


def is_stdin(value: str) -> bool:
    return value == STDIN


def argv_reads_stdin(argv: Iterable[str]) -> bool:
    return any(is_stdin(word) or word.endswith(f"={STDIN}") or word in _ATTACHED_SHORT for word in argv)


def read_stdin() -> str:
    return sys.stdin.read()


def text_or_stdin(value: str) -> str:
    if not is_stdin(value):
        return value
    if not (text := read_stdin()).strip():
        raise SystemExit(EMPTY_STDIN)
    return text
