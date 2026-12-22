"""The simple commands of a coordinator's shell command, and of what it runs, as the limit rules read them.

A part is understood only when each of its words is accounted for: no assignment changes which program runs or where
git looks, each wrapper in front of it takes only options it is known to take (one that runs it in another directory
reads as a ``cd`` there first), git takes only global options it is known to take, a shell runs a ``-c`` script that
is read the same way, and ``eval``'s words are read as a command. Anything else (a relay such as ``xargs``, a shell
reading its script from elsewhere, a ``find`` that runs or writes, a directory move the reader cannot place, an
unmodelled program handed a program the rules read) makes the whole command unreadable, to be issued again as plain
simple commands. A command the strict reader refuses is split as best it can be, the command a relay starts read as a
part of its own, so a limit it crosses can be named.
"""

import re
from dataclasses import dataclass
from itertools import pairwise

from teatree.agents.coordinator_reader_flags import READER_FLAGS
from teatree.agents.coordinator_shell import (
    DIRECTORY_MOVES,
    UNPLACED_MOVES,
    Unresolvable,
    cd_target,
    is_literal_path,
    may_set_cdpath,
    read_simple_commands,
)
from teatree.agents.heredoc_text import here_documents, text_heredoc_call
from teatree.agents.shell_tokens import substitutions, uses_control_flow, without_reserved_words
from teatree.agents.shell_wrapper import (
    FIND_RUNNERS,
    FIND_WRITERS,
    SHELLS,
    WRAPPERS,
    relayed_command,
    unwrap,
    wrapper_script,
)
from teatree.core.push.identity_env_names import IDENTITY_ENV_NAMES
from teatree.hooks._shell_lexer import OPERATOR_CHARS, ShellWordError, Token, TokenKind, read_shell
from teatree.hooks.scanning_off import HOOK_PROGRAMS
from teatree.utils.git_containment.plain_words import unplain_word

Argv = tuple[str, ...]

_MAX_DEPTH = 3
_EVAL = "eval"
_CD = "cd"
_FIND = "find"
_GIT = "git"
_EXPORTERS = frozenset({"export", "declare", "typeset", "local", "readonly"})
#: The git environment that changes nothing about which repository, hooks or configuration git reads.
_PLAIN_GIT_ENV = frozenset({*IDENTITY_ENV_NAMES, "GIT_TERMINAL_PROMPT"})
#: The environment that changes which program or startup script runs.
_PROGRAM_ENV = frozenset({"PATH", "BASH_ENV", "ENV", "LD_PRELOAD"})
#: Programs whose run the rules read: handed to a program this reader does not model, they would run unread.
_READ_PROGRAMS = frozenset({_GIT, _EVAL, _FIND, *HOOK_PROGRAMS, *SHELLS, *WRAPPERS})
#: Programs that take another program's name only as data: to search for, print, look up or read.
_NAMES_ARE_DATA = frozenset(
    {*READER_FLAGS, _GIT, _FIND, _EVAL, *SHELLS, "gh", "glab", "t3", "echo", "printf", "which", "type", "whereis"}
    | {"man", "test", "["}
)
#: A redirect as the raw text shows it, read beside the tokens so that one they drop is never missed.
_RAW_REDIRECT = re.compile(r">{1,2}\|?[ \t]*([^\s;&|<>()]+)")
_PROCESS_SUBSTITUTION = Unresolvable("it redirects into a process substitution, a command this screen cannot see")
_HIDDEN_SCRIPT = Unresolvable("it starts a shell whose script this reader cannot see; run the commands themselves")
_TOO_DEEP = Unresolvable("it nests one shell inside another too deeply; run the commands themselves")
_FIND_ACTS = Unresolvable("find runs a command or writes on what it finds, which this reader cannot see")
_CONTROL_FLOW = Unresolvable("it uses the shell's control flow, a group or a function; run the steps as plain commands")


def program_name(token: str) -> str:
    return token.rsplit("/", 1)[-1]


def _split(command: str) -> list[Argv]:
    text = here_documents(command).parsed_executable or command
    try:
        tokens = read_shell(text).tokens
    except ShellWordError as exc:
        tokens = read_shell(exc.complete_prefix).tokens
    segments: list[list[str]] = [[]]
    for token in tokens:
        if token.kind is TokenKind.OP:
            if "<" not in token.value and ">" not in token.value:
                segments.append([])
        else:
            segments[-1].append(token.value)
    return [kept for segment in segments if (kept := tuple(without_reserved_words(segment)))]


@dataclass(frozen=True, slots=True)
class Redirects:
    """The literal files a command writes through a redirect, those it empties first, and each named at run time."""

    targets: tuple[str, ...] = ()
    unread: tuple[str, ...] = ()
    overwritten: tuple[str, ...] = ()


def redirect_targets(command: str) -> Redirects | Unresolvable:
    """Every file *command* writes through a redirect, read from the same tokens as its parts, quotes removed.

    Every operator that holds ``>`` writes, except one that duplicates a descriptor (``2>&1``). A target that is not a
    literal path, a command whose tokens cannot be read, and a redirect the raw text shows that the tokens do not
    account for are *unread* (the whole command when its tokens cannot be read); a process substitution is a command
    of its own, so it is unresolvable.
    """
    try:
        tokens = read_shell(command).tokens
    except ShellWordError as exc:
        return Unresolvable(str(exc))
    targets: list[str] = []
    unread: list[str] = []
    overwritten: list[str] = []
    for op, word in pairwise([*tokens, Token("", TokenKind.WORD)]):
        operator, target = op.value, word.value
        if op.kind is not TokenKind.OP or ">" not in operator:
            continue
        if word.raw.startswith(("<(", ">(")):
            return _PROCESS_SUBSTITUTION
        if operator.endswith("&") and (target.isdigit() or target == "-"):
            continue
        if "(" in operator or target == "(":
            return _PROCESS_SUBSTITUTION
        if not target or set(target) <= OPERATOR_CHARS or not is_literal_path(target):
            unread.append(target)
        else:
            targets.append(target)
            overwritten.extend(() if ">>" in operator else (target,))
    quoted = [token.value for token in tokens if token.kind is TokenKind.WORD and ">" in token.value]
    for raw in _RAW_REDIRECT.findall(command):
        word = raw.strip("'\"")
        known = any(target.startswith(word) for target in (*targets, *unread)) or any(word in token for token in quoted)
        unread.extend(() if known or word.isdigit() else (raw,))
    return Redirects(tuple(targets), unread=tuple(unread), overwritten=tuple(overwritten))


def _moves(directories: list[str]) -> list[Argv]:
    return [(_CD, directory if directory.startswith(("/", "~")) else f"./{directory}") for directory in directories]


def _assignment_why(word: str) -> str:
    name = word.partition("=")[0]
    if name in _PROGRAM_ENV or (name.startswith("GIT_") and name not in _PLAIN_GIT_ENV):
        return f"it sets {name}, which changes what runs or where git looks; run the command without it"
    return ""


type Why = str | Unresolvable


def _exports_why(program: str, argv: Argv) -> Why:
    exported = argv[1:] if program in _EXPORTERS else ()
    return next((reason for word in exported if (reason := _assignment_why(word))), "")


def _moves_why(program: str, argv: Argv, *, cdpath: bool) -> Why:
    if program in UNPLACED_MOVES:
        return f"{program} moves to a directory this reader cannot see; cd to the path itself"
    target = cd_target(argv, cdpath=cdpath) if program in DIRECTORY_MOVES else ""
    return target if isinstance(target, Unresolvable) else ""


def _find_why(program: str, argv: Argv) -> Why:
    return _FIND_ACTS if program == _FIND and (FIND_RUNNERS | FIND_WRITERS) & set(argv[1:]) else ""


def _git_why(program: str, argv: Argv) -> Why:
    found = unplain_word(argv) if program == _GIT else None
    return f"git {found} may change what git runs or where it looks; run git without it" if found else ""


def _handed_why(program: str, argv: Argv) -> Why:
    handed = next((word for word in argv[1:] if program_name(word) in _READ_PROGRAMS), None)
    if handed is None or program in _NAMES_ARE_DATA:
        return ""
    return f"it hands {handed} to {program}, which this reader does not model; run {handed} itself"


_PROGRAM_CHECKS = (_exports_why, _find_why, _git_why, _handed_why)


def _understood(simple: Argv, *, cdpath: bool) -> list[Argv] | Unresolvable:
    """*simple* as its parts, a ``cd`` to each directory a wrapper runs it in first; else what is not understood."""
    unwrapped = unwrap(list(simple), strict=True)
    argv = tuple(unwrapped.program) or simple
    assigned = next((reason for word in unwrapped.assignments if (reason := _assignment_why(word))), "")
    program = program_name(argv[0])
    checked = (found for check in _PROGRAM_CHECKS if (found := check(program, argv)))
    why = unwrapped.why or assigned or _moves_why(program, argv, cdpath=cdpath) or next(checked, "")
    if isinstance(why, Unresolvable):
        return why
    return Unresolvable(why) if why else [*_moves(unwrapped.directories), argv]


def _payloads(argv: Argv) -> list[str] | Unresolvable:
    """What *argv* runs as a command of its own: a shell's ``-c`` script, ``eval``'s words."""
    program = program_name(argv[0])
    if program == _EVAL:
        return [" ".join(argv[1:])]
    if program in SHELLS:
        script = wrapper_script(list(argv))
        return _HIDDEN_SCRIPT if script is None else [script]
    return []


def strict_commands(
    command: str, depth: int = 0, *, cdpath: bool | None = None, texts: list[str] | None = None
) -> list[Argv] | Unresolvable:
    """Every simple command in *command* and in what it runs, each understood word by word; else why it is not.

    *texts*, when given, gathers each text read: the command and every script or ``eval`` text it runs.
    """
    if texts is not None:
        texts.append(command)
    parsed = _CONTROL_FLOW if uses_control_flow(command) else read_simple_commands(command)
    if isinstance(parsed, Unresolvable):
        return parsed
    named = may_set_cdpath(command) if cdpath is None else cdpath
    found: list[Argv] = []
    for simple in parsed:
        parts = _understood(simple, cdpath=named)
        if isinstance(parts, Unresolvable):
            return parts
        for argv in parts:
            found.append(argv)
            payloads = _payloads(argv)
            if isinstance(payloads, Unresolvable):
                return payloads
            if payloads and depth >= _MAX_DEPTH:
                return _TOO_DEEP
            for payload in payloads:
                inner = strict_commands(payload, depth + 1, cdpath=named, texts=texts)
                if isinstance(inner, Unresolvable):
                    return inner
                found.extend(inner)
    return found


def commands(command: str) -> list[Argv]:
    """Every simple command in *command* and in what it runs: read strictly when it can be, else as best it can."""
    strict = strict_commands(command)
    return _lenient_commands(command) if isinstance(strict, Unresolvable) else strict


def read_texts(command: str) -> list[str]:
    """Every text the readers read for *command*: it, and each script, ``eval`` text or substitution it runs."""
    texts: list[str] = []
    if isinstance(strict_commands(command, texts=texts), Unresolvable):
        texts.clear()
        _lenient_commands(command, texts=texts)
    return texts


def _lenient_commands(command: str, depth: int = 0, texts: list[str] | None = None) -> list[Argv]:
    command = text_heredoc_call(command) or command
    if texts is not None:
        texts.append(command)
    found = [argv for segment in _split(command) for argv in _lenient_segment(segment, depth, texts)]
    if depth < _MAX_DEPTH:
        for inner in substitutions(command) or []:
            found.extend(_lenient_commands(inner, depth + 1, texts))
    return found


def _lenient_segment(segment: Argv, depth: int, texts: list[str] | None = None) -> list[Argv]:
    """*segment*'s parts, and those of the script, the ``eval`` words or the relayed command it runs."""
    found: list[Argv] = []
    unwrapped = unwrap(list(segment))
    for argv in (*_moves(unwrapped.directories), tuple(unwrapped.program) or segment):
        found.append(argv)
        if depth >= _MAX_DEPTH:
            continue
        payloads = _payloads(argv)
        for payload in () if isinstance(payloads, Unresolvable) else payloads:
            found.extend(_lenient_commands(payload, depth + 1, texts))
        if relayed := relayed_command(argv):
            found.extend(_lenient_segment(tuple(relayed), depth + 1, texts))
    return found
