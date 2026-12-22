"""The files a part changes by name, and how: what a remover, a mover, a copier, an extractor or an editor names.

A program here changes the paths its words name, so where they lead decides whether the change touches git's hooks or
removes work. Any other program that is not known to only read may still change files, as code it runs decides; the
screen reads its words for a hook path, never its placement.
"""

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from itertools import pairwise
from pathlib import PurePath

from teatree.agents.shell_wrapper import FIND_LINK_OPTIONS, FIND_PRIMARIES, FIND_RUNNERS, FIND_WRITERS
from teatree.utils.git_containment.argv import is_git, verb_index
from teatree.utils.git_containment.plain_words import config_reads

type Argv = Sequence[str]

_END_OF_OPTIONS = "--"
_REMOVERS = frozenset({"rm", "unlink", "shred", "rmdir"})
_COPIERS = frozenset({"cp", "install", "ln"})
_RSYNC = "rsync"
_MOVER = "mv"
_MODE_FIRST = frozenset({"chmod", "chown", "chgrp"})
_OPERAND_CHANGERS = frozenset({"truncate", "touch", "mkdir", "patch"}) | _MODE_FIRST
_EDITORS = frozenset({"sed", "perl", "ruby", "awk", "gawk"})
#: Programs whose words name the files they change.
FILE_CHANGERS = (
    _REMOVERS | _COPIERS | _OPERAND_CHANGERS | _EDITORS | {_MOVER, _RSYNC, "tee", "dd", "tar", "unzip", "find"}
)
_RECURSIVE_LETTERS = frozenset("rRa")
#: Long options that change a whole tree; git's and GNU's parsers take any unambiguous prefix of a long option.
_RECURSIVE_LONG = ("--recursive", "--archive")
#: The long options a remover takes that change nothing below a directory; any other one is read as recursive.
_REMOVER_LONG = ("--force", "--interactive", "--one-file-system", "--no-preserve-root", "--preserve-root", "--dir")
_REMOVER_LONG += ("--verbose", "--help", "--version", "--iterations", "--size", "--zero", "--exact", "--remove")
#: The shortest prefix of a long option read as it: two dashes and three letters.
_SHORTEST_PREFIX = 5
_RSYNC_DELETES = "--del"
_RSYNC_MOVES = "--remove-source-files"
#: The shortest prefix rsync reads as ``--remove-source-files`` rather than ``--remote-option``.
_RSYNC_MOVES_SHORTEST = len("--remov")
_FIND_OPTIMISATION = re.compile(r"-O\d*")
_FIND_DEBUG = "-D"
_SOURCE_AND_DESTINATION = 2
_TARGET = frozenset({"-t", "--target-directory"})
_VALUED = frozenset({"-t", "--target-directory", "-m", "--mode", "-o", "--owner", "-g", "--group", "-S", "--suffix"})
_VALUED |= frozenset({"-s", "--size", "--reference", "--exclude", "--include", "-e", "--rsh"})
_FIND_STARTS = ("-", "(", "!", ",")
_DIRECTORY = "."


@dataclass(frozen=True, slots=True)
class Change:
    """A path a part changes: below it too (*recursive*), away (*removes*), replaced (*overwrites*).

    *whole* is false when the part changes only what it finds below the path, never the path as a whole.
    """

    word: str
    recursive: bool = False
    removes: bool = False
    overwrites: bool = False
    whole: bool = True


def changes_files(argv: Argv) -> bool:
    """Whether *argv* changes files by name, or writes git's settings (which file depends on where it runs)."""
    verb = verb_index(argv) if is_git(argv) else None
    return bool(named_changes(argv)) or (
        verb is not None and argv[verb] == "config" and not config_reads(argv[verb + 1 :])
    )


def named_changes(argv: Argv) -> tuple[Change, ...]:
    """The paths *argv* changes by name, read the way its program reads its words; ``()`` for any other program."""
    program = PurePath(argv[0]).name if argv else ""
    reader = _READERS.get(program)
    return reader(tuple(argv[1:])) if reader is not None else ()


def _split(words: Argv) -> tuple[list[str], list[str]]:
    """*words* as options (each with its value) and operands; after ``--`` every word is an operand."""
    options: list[str] = []
    operands: list[str] = []
    index = 0
    while index < len(words):
        word = words[index]
        index += 1
        if word == _END_OF_OPTIONS:
            operands.extend(words[index:])
            break
        if word.startswith("-") and len(word) > 1:
            options.append(word)
            if word in _VALUED and index < len(words):
                options.append(words[index])
                index += 1
        else:
            operands.append(word)
    return options, operands


def _long_names(options: list[str]) -> list[str]:
    return [option.partition("=")[0] for option in options if option.startswith("--")]


def _recursive(options: list[str], *, known: tuple[str, ...] = ()) -> bool:
    """A recursive short letter, a prefix of a recursive long option, or a long option outside *known* when given."""
    clusters = (option[1:] for option in options if option.startswith("-") and not option.startswith("--"))
    if any(_RECURSIVE_LETTERS & set(cluster) for cluster in clusters):
        return True
    for name in _long_names(options):
        prefixes = any(long.startswith(name) for long in _RECURSIVE_LONG)
        if prefixes and (known or len(name) >= _SHORTEST_PREFIX):
            return True
        if known and not any(long.startswith(name) for long in known):
            return True
    return False


def _value(options: list[str], names: frozenset[str]) -> str | None:
    """The value of the first of *names* in *options*: the next word, after ``=``, or a short option's own tail."""
    for word, following in pairwise([*options, ""]):
        name, equals, value = word.partition("=")
        if word in names:
            return following
        if equals and name in names:
            return value
        if not word.startswith("--") and word[:2] in names:
            return word[2:]
    return None


def _removed(words: Argv) -> tuple[Change, ...]:
    options, operands = _split(words)
    return tuple(Change(word, recursive=_recursive(options, known=_REMOVER_LONG), removes=True) for word in operands)


def _moved(words: Argv) -> tuple[Change, ...]:
    options, operands = _split(words)
    target = _value(options, _TARGET)
    sources, destination = (operands, target) if target is not None else (operands[:-1], operands[-1:] and operands[-1])
    moved = tuple(Change(word, recursive=True) for word in sources)
    return (*moved, Change(destination, recursive=True, overwrites=True)) if destination else moved


def _copied(words: Argv) -> tuple[Change, ...]:
    options, operands = _split(words)
    destination = _value(options, _TARGET) or (operands[-1] if len(operands) > 1 else None)
    return (Change(destination, recursive=_recursive(options), overwrites=True),) if destination else ()


def _operands(words: Argv) -> tuple[Change, ...]:
    options, operands = _split(words)
    return tuple(Change(word, recursive=_recursive(options)) for word in operands)


def _mode_first(words: Argv) -> tuple[Change, ...]:
    options, operands = _split(words)
    return tuple(Change(word, recursive=_recursive(options)) for word in operands[1:])


def _teed(words: Argv) -> tuple[Change, ...]:
    options, operands = _split(words)
    appends = bool({"-a", "--append"} & set(options))
    return tuple(Change(word, overwrites=not appends) for word in operands)


def _dd(words: Argv) -> tuple[Change, ...]:
    return tuple(Change(word.removeprefix("of="), overwrites=True) for word in words if word.startswith("of="))


def _found(words: Argv) -> tuple[Change, ...]:
    if not (FIND_RUNNERS | FIND_WRITERS) & set(words):
        return ()
    rest = list(words[_find_paths(words)[0] :])
    roots = next((rest[:index] for index, word in enumerate(rest) if word.startswith(_FIND_STARTS)), rest)
    return tuple(Change(root, recursive=True, removes=True, whole=False) for root in roots or [_DIRECTORY])


def _find_paths(words: Argv) -> tuple[int, str]:
    """Where ``find``'s paths start, past its leading options, and a word there it does not know (``""`` if none)."""
    index = 0
    while index < len(words):
        word = words[index]
        if word in FIND_LINK_OPTIONS or _FIND_OPTIMISATION.fullmatch(word):
            index += 1
        elif word == _FIND_DEBUG:
            index += 2
        else:
            return index, word if word.startswith("-") and word not in FIND_PRIMARIES else ""
    return index, ""


def unread_change(argv: Argv) -> str:
    """The word that keeps a file changer's paths from being read: an option ``find`` does not know before them."""
    acting = PurePath(argv[0]).name == "find" and bool((FIND_RUNNERS | FIND_WRITERS) & set(argv[1:])) if argv else False
    return _find_paths(argv[1:])[1] if acting else ""


def _rsynced(words: Argv) -> tuple[Change, ...]:
    """The destination of ``rsync``, removed below too with ``--del*``; its sources removed by its moving option."""
    options, operands = _split(words)
    recursive = _recursive(options)
    names = _long_names(options)
    deletes = any(name.startswith(_RSYNC_DELETES) for name in names)
    moves = any(len(name) >= _RSYNC_MOVES_SHORTEST and _RSYNC_MOVES.startswith(name) for name in names)
    if len(operands) < _SOURCE_AND_DESTINATION:
        return ()
    sources = tuple(Change(word, recursive=recursive, removes=True) for word in operands[:-1]) if moves else ()
    return (*sources, Change(operands[-1], recursive=recursive, removes=deletes, overwrites=True))


def _tar(words: Argv) -> tuple[Change, ...]:
    letters = words[0] if words and not words[0].startswith("-") else ""
    clusters = "".join(word[1:] for word in words if word.startswith("-") and not word.startswith("--"))
    extracts = "x" in letters or "x" in clusters or bool({"--extract", "--get"} & set(words))
    if not extracts:
        archive = _archive(words, letters)
        return (Change(archive, overwrites=True),) if archive else ()
    directory = _value(list(words), frozenset({"-C", "--directory"}))
    return (Change(directory or _DIRECTORY, recursive=True),)


def _archive(words: Argv, letters: str) -> str | None:
    if "f" in letters:
        return words[1] if len(words) > 1 else None
    for word, following in pairwise([*words, ""]):
        if word.startswith("--file="):
            return word.partition("=")[2]
        if word == "--file" or (word.startswith("-") and not word.startswith("--") and word.endswith("f")):
            return following or None
    return None


def _unzipped(words: Argv) -> tuple[Change, ...]:
    return (Change(_value(list(words), frozenset({"-d"})) or _DIRECTORY, recursive=True),)


def _edited(words: Argv) -> tuple[Change, ...]:
    """An editor's words when it edits in place (``-i`` in any cluster, ``--in-place``, awk's ``-i inplace``)."""
    clusters = (word[1:] for word in words if word.startswith("-") and not word.startswith("--"))
    in_place = any(word.startswith("--in") for word in words) or any("i" in c or "I" in c for c in clusters)
    return tuple(Change(word) for word in words if not word.startswith("-")) if in_place else ()


_READERS: dict[str, Callable[[Argv], tuple[Change, ...]]] = {
    **dict.fromkeys(_REMOVERS, _removed),
    **dict.fromkeys(_COPIERS, _copied),
    **dict.fromkeys(_OPERAND_CHANGERS - _MODE_FIRST, _operands),
    **dict.fromkeys(_MODE_FIRST, _mode_first),
    **dict.fromkeys(_EDITORS, _edited),
    _MOVER: _moved,
    "tee": _teed,
    "dd": _dd,
    "find": _found,
    _RSYNC: _rsynced,
    "tar": _tar,
    "unzip": _unzipped,
}
