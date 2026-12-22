"""What a bridged command may name on disk: the run's own checkouts, whatever the command and whichever word names it.

Every word counts, so a new command or option is covered without a list: a word is read as a path from the child's
working directory, symlinks followed, and must land in one of the run's own checkouts. A word that names nothing on
disk under the working directory is plain text. Content a command takes over standard input never touches this.
"""

import os
from collections.abc import Iterable, Sequence
from pathlib import Path

STDIN_HINT = "pass the content over standard input instead"


def _readings(word: str) -> tuple[str, ...]:
    """The word itself, the value of ``--option=value`` and the value glued to a short option (``-ovalue``)."""
    readings = [word]
    if word.startswith("-"):
        _name, separator, value = word.partition("=")
        if separator:
            readings.append(value)
        if not word.startswith("--") and len(word) > len("-o"):
            readings.append(word[len("-o") :])
    return tuple(reading for reading in readings if reading)


def _named(reading: str, cwd: Path) -> Path:
    path = Path(reading).expanduser() if reading.startswith("~") else Path(reading)
    return (cwd / path).resolve()


def own_checkouts(checkouts: Iterable[str]) -> tuple[Path, ...]:
    return tuple(Path(checkout).resolve() for checkout in checkouts if checkout)


def is_inside(path: Path, roots: Sequence[Path]) -> bool:
    return any(path.is_relative_to(root) for root in roots)


def reach_refusal(words: Sequence[str], cwd: Path, checkouts: Sequence[Path]) -> str | None:
    """Why one of *words* would have the worker read or write outside *checkouts*, or ``None`` when none does."""
    for word in words:
        for reading in _readings(word):
            try:
                named = _named(reading, cwd)
            except (OSError, ValueError, RuntimeError):
                return f"{word!r} cannot be read as a path, so it may lead outside the run's checkout: {STDIN_HINT}"
            if is_inside(named, checkouts):
                continue
            # Outside a checkout the command is served in an empty folder, so "." names what it starts with anyway.
            plain_text = named.is_relative_to(cwd) and not os.path.lexists(named)
            if named != cwd and not plain_text:
                return f"{word!r} names {named}, outside this run's own checkout: {STDIN_HINT}"
    return None
