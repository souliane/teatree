"""Where each part of a shell command may run: the one directory tracking every screen reads a command with."""

from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

from teatree.agents.coordinator_allowlist import program_of
from teatree.agents.coordinator_commands import commands
from teatree.agents.coordinator_path_rules import ProtectedPaths
from teatree.agents.coordinator_shell import (
    DIRECTORY_MOVES,
    UNPLACED_MOVES,
    Simple,
    Unresolvable,
    bare_move,
    cd_target,
    may_set_cdpath,
)
from teatree.utils.credential_scrub import carries_token_literal

#: How a screen's line starts when it could not place or read a call: the call is issued again in plain form.
UNREAD_PREFIX = "this screen could not place or read it: "
#: The moves of one call the walk follows; each may double the places a later part runs in, so past it none is placed.
MOST_MOVES = 5
#: The longest part of a call a held line quotes.
_QUOTED_LIMIT = 80
_CARRIES_A_CREDENTIAL = "a part that carries a credential"
_TOO_MANY_MOVES = f"it moves more than {MOST_MOVES} times in one call; split it"


def held_quote(fragment: str) -> str:
    """*fragment* of a call as a held line shows it: never a credential, never longer than a short line."""
    if carries_token_literal(fragment):
        return _CARRIES_A_CREDENTIAL
    return f"`{fragment if len(fragment) <= _QUOTED_LIMIT else fragment[:_QUOTED_LIMIT] + '...'}`"


@dataclass(frozen=True, slots=True)
class Part:
    """One simple command, every directory it may run in, and what keeps it from being placed.

    Once a move went where the walk cannot follow (a target the shell works out at run time, ``cd -``, ``popd``, a bare
    name in a call that may set ``CDPATH``, one move too many), where every later part
    runs is not known, whatever moves come after it: *unplaced* is then the first such move's line, naming the move
    and how to write it so it can be placed.
    """

    argv: Simple
    bases: tuple[Path, ...]
    unplaced: str = ""


def directories(
    parts: Sequence[Simple], start: tuple[Path, ...], protected: ProtectedPaths, *, cdpath: bool = False
) -> Iterator[Part]:
    """Each simple command with every directory it may run in: *start*, and each ``cd`` before it taken from each.

    The last one is where a shell that ran every ``cd`` in order would be; the others cover a ``cd`` that a subshell
    or a ``sh -c`` script kept to itself. A move past :data:`MOST_MOVES`, or one the walk cannot place, leaves every
    later part unplaced where it stood, so no consumer reads fewer places as a placed part.
    """
    bases = start
    unplaced = ""
    moves = 0
    for argv in parts:
        yield Part(argv, bases, unplaced)
        if unplaced or program_of(argv[0]) not in DIRECTORY_MOVES | UNPLACED_MOVES:
            continue
        unplaced = _lost(argv, cdpath=cdpath)
        target = cd_target(argv, cdpath=cdpath)
        if unplaced or not isinstance(target, str):
            continue
        moves += 1
        if moves > MOST_MOVES:
            unplaced = _TOO_MANY_MOVES
            continue
        last = protected.resolve(target, bases[-1])
        moved = dict.fromkeys((*bases, *(protected.resolve(target, base) for base in bases)))
        bases = (*(base for base in moved if base != last), last)


def walk(command: str, start: tuple[Path, ...], protected: ProtectedPaths) -> list[Part]:
    """Each part of *command*, read strictly when it can be and as best it can otherwise, with where it may run.

    A move the walk cannot place leaves every part after it unplaced, so the screen holds what those parts change.
    """
    return list(directories(commands(command), start, protected, cdpath=may_set_cdpath(command)))


def _lost(argv: Simple, *, cdpath: bool) -> str:
    """The line for a move *argv* the walk cannot place, naming how to write it; ``""`` for a move it can."""
    program = program_of(argv[0])
    moved = held_quote(" ".join(argv))
    if program in UNPLACED_MOVES:
        return f"{moved} goes to a directory this screen cannot see; cd to the literal path"
    if cdpath and (bare := bare_move(argv)) is not None:
        name = bare if moved.startswith("`") and len(bare) <= _QUOTED_LIMIT else "name"
        return f"{moved} may land anywhere CDPATH names; write cd ./{name} or the absolute path"
    target = cd_target(argv, cdpath=cdpath)
    return f"{moved}: {target.why}" if isinstance(target, Unresolvable) else ""
