"""Read the script a shell wrapper (``bash -lc '<script>'``) runs, without evaluating it.

Stdlib-only: the agent harnesses read commands with it before any Django setup.
"""

import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import PurePath

from teatree.hooks._program_start import UV_RUN_VALUE_OPTIONS
from teatree.hooks._shell_lexer import ShellWordError, TokenKind, read_shell, split_words

SHELLS = frozenset({"bash", "sh", "zsh", "dash", "ksh"})
#: The paths a shell or ``source`` reads its standard input through as a script.
STDIN_SCRIPTS = frozenset({"/dev/stdin", "/dev/fd/0"})
FIND_RUNNERS = frozenset({"-exec", "-execdir", "-ok", "-okdir"})
_FIND_RUNNER_ENDS = frozenset({";", "+"})
_SHELL_LONG_OPTIONS_WITH_VALUE = frozenset({"--rcfile", "--init-file"})
#: What ``find`` does to what it finds besides listing it: run a command on it, or write.
FIND_WRITERS = frozenset({"-delete", "-fprint", "-fprint0", "-fprintf", "-fls"})
#: How ``find`` follows links, given before its paths; ``-D`` takes a debug word and ``-O<n>`` sets its optimisation.
FIND_LINK_OPTIONS = frozenset({"-H", "-L", "-P"})
#: ``find``'s tests, actions and operators: a word before the paths that starts with ``-`` and is none of these, nor a
#: leading option, is one this screen does not know.
FIND_PRIMARIES = (
    FIND_RUNNERS
    | FIND_WRITERS
    | frozenset({"-name", "-iname", "-path", "-ipath", "-wholename", "-iwholename", "-regex", "-iregex", "-regextype"})
    | frozenset({"-lname", "-ilname", "-type", "-xtype", "-maxdepth", "-mindepth", "-mtime", "-mmin", "-atime"})
    | frozenset({"-amin", "-ctime", "-cmin", "-newer", "-anewer", "-cnewer", "-newermt", "-size", "-perm", "-user"})
    | frozenset({"-group", "-uid", "-gid", "-links", "-inum", "-samefile", "-empty", "-true", "-false", "-readable"})
    | frozenset({"-writable", "-executable", "-nouser", "-nogroup", "-xdev", "-mount", "-depth", "-follow"})
    | frozenset({"-noleaf", "-daystart", "-prune", "-quit", "-print", "-print0", "-printf", "-ls", "-not", "-a"})
    | frozenset({"-o", "-and", "-or", "-help", "-version", "-fstype", "-used", "-context"})
)
_ASSIGNMENT = re.compile(r"[A-Za-z_]\w*=.*", re.DOTALL)
_END_OF_OPTIONS = "--"


@dataclass(frozen=True, slots=True)
class Wrapper:
    """What a program that runs another takes first: switches, options with a value, operands, and what they mean."""

    switches: frozenset[str] = frozenset()
    valued: frozenset[str] = frozenset()
    #: Valued options that run the command in the directory they name.
    directories: frozenset[str] = frozenset()
    #: ``env -S``: valued options whose words are the command it runs, ahead of the rest.
    split_string: frozenset[str] = frozenset()
    #: Words between the options and the command: ``timeout``'s duration, ``flock``'s lock file.
    operands: int = 0
    #: ``nice -5``: an option that is only a number.
    numbered: bool = False
    #: ``xargs``, ``parallel``: the command's last words are read at run time, so it is never what is written; it is the
    #: program itself, never taken off.
    relays: bool = False


def _names(*names: str) -> frozenset[str]:
    return frozenset(names)


_UV_RUN = "uv run"
WRAPPERS: Mapping[str, Wrapper] = {
    "env": Wrapper(
        _names("-i", "--ignore-environment", "-0", "--null", "-v", "--debug", "-"),
        _names("-u", "--unset", "-C", "--chdir", "-S", "--split-string"),
        directories=_names("-C", "--chdir"),
        split_string=_names("-S", "--split-string"),
    ),
    "timeout": Wrapper(
        _names("--preserve-status", "--foreground", "-v", "--verbose"),
        _names("-s", "--signal", "-k", "--kill-after"),
        operands=1,
    ),
    "nice": Wrapper(valued=_names("-n", "--adjustment"), numbered=True),
    "sudo": Wrapper(
        _names("-E", "--preserve-env", "-H", "--set-home", "-n", "--non-interactive", "-S", "--stdin", "-k"),
        _names(
            "-u", "--user", "-g", "--group", "-D", "--chdir", "-C", "--close-from", "-h", "--host", "-p", "--prompt"
        ),
        directories=_names("-D", "--chdir"),
    ),
    "doas": Wrapper(_names("-n"), _names("-u", "-C")),
    "nohup": Wrapper(),
    "command": Wrapper(_names("-p", "-v", "-V")),
    "exec": Wrapper(_names("-c", "-l"), _names("-a")),
    "time": Wrapper(_names("-p")),
    "builtin": Wrapper(),
    "busybox": Wrapper(),
    "setsid": Wrapper(_names("-c", "--ctty", "-f", "--fork", "-w", "--wait")),
    "stdbuf": Wrapper(valued=_names("-i", "-o", "-e", "--input", "--output", "--error")),
    "ionice": Wrapper(_names("-t", "--ignore"), _names("-c", "--class", "-n", "--classdata")),
    "flock": Wrapper(
        _names("-s", "--shared", "-x", "-e", "--exclusive", "-u", "--unlock", "-n", "--nonblock", "-o", "--close"),
        _names("-w", "--wait", "--timeout", "-E", "--conflict-exit-code"),
        operands=1,
    ),
    "xargs": Wrapper(
        _names("-0", "--null", "-r", "--no-run-if-empty", "-t", "--verbose", "-p", "-x"),
        _names("-a", "--arg-file", "-d", "--delimiter", "-E", "-I", "-L", "-n", "--max-args", "-P", "-s"),
        relays=True,
    ),
    "parallel": Wrapper(relays=True),
    _UV_RUN: Wrapper(
        _names("--frozen", "--locked", "--no-sync", "--all-extras", "--no-dev", "--dev", "--isolated", "--active")
        | _names("--offline", "--no-project", "--exact", "--inexact", "--no-editable", "-q", "--quiet", "-v")
        | _names("--verbose", "--no-cache", "-n", "--all-packages", "--all-groups", "--no-default-groups")
        | _names("--only-dev", "--no-env-file", "--refresh", "--reinstall", "--compile-bytecode", "--no-progress")
        | _names("--native-tls", "--preview", "--no-config", "--managed-python", "--no-managed-python", "-m")
        | _names("--module", "--script"),
        UV_RUN_VALUE_OPTIONS,
        directories=_names("--directory", "--project"),
    ),
}


@dataclass(frozen=True, slots=True)
class Unwrapped:
    """A command with its leading assignments and wrappers taken off, and what they set for it and where they run it.

    *why* says what in the wrappers was not understood; a strict reader refuses the command for it.
    """

    program: list[str]
    directories: list[str] = field(default_factory=list)
    assignments: list[str] = field(default_factory=list)
    why: str = ""


def simple_commands(command: str) -> Iterator[list[str]]:
    """Each simple command's arguments between shell operators."""
    current: list[str] = []
    for token in read_shell(command).tokens:
        if token.kind is TokenKind.OP:
            if current:
                yield current
            current = []
        else:
            current.append(token.value)
    if current:
        yield current


def _option(option: str, with_value: frozenset[str], argv: list[str]) -> tuple[str, str | None]:
    """An option's name and its value, attached (``--chdir=x``, ``-Cx``) or taken from the next word."""
    name, equals, attached = option.partition("=")
    if equals:
        return name, attached
    if name in with_value:
        return name, argv.pop(0) if argv else None
    short, rest = name[:2], name[2:]
    if not name.startswith("--") and rest and short in with_value:
        return short, rest
    return name, None


def _take_options(name: str, wrapper: Wrapper, argv: list[str], directories: list[str]) -> str:
    """Take *wrapper*'s options off the front of *argv*, skipping one it does not know; the first not understood."""
    why = ""
    while argv and argv[0].startswith("-") and (argv[0] != "-" or "-" in wrapper.switches):
        option = argv.pop(0)
        if option == _END_OF_OPTIONS:
            break
        flag, value = _option(option, wrapper.valued, argv)
        if flag in wrapper.valued:
            if value is None:
                why = why or f"{name} {option} takes a value"
            elif flag in wrapper.split_string:
                try:
                    argv[:0] = split_words(value)
                except ShellWordError:
                    why = why or f"{name} {option} takes a value this reader cannot split"
            elif flag in wrapper.directories:
                directories.append(value)
        elif flag not in wrapper.switches and not (wrapper.numbered and option[1:].isdigit()):
            why = why or f"{name} {option} is not an option this reader knows"
    if len(argv) < wrapper.operands:
        return why or f"{name} names no command"
    del argv[: wrapper.operands]
    return why


def _wrapper_at(argv: list[str]) -> tuple[str, int] | None:
    name = PurePath(argv[0]).name
    if name == "uv" and argv[1:2] == ["run"]:
        return _UV_RUN, 2
    return (name, 1) if name in WRAPPERS else None


def unwrap(argv: list[str], *, strict: bool = False) -> Unwrapped:
    """*argv* with its leading assignments and wrappers taken off; *strict* stops at the first word not understood."""
    words = list(argv)
    directories: list[str] = []
    assignments: list[str] = []
    while words:
        if _ASSIGNMENT.fullmatch(words[0]):
            assignments.append(words.pop(0))
            continue
        if (found := _wrapper_at(words)) is None:
            break
        name, length = found
        wrapper = WRAPPERS[name]
        if wrapper.relays:
            why = f"{name} runs a command it completes at run time" if strict else ""
            return Unwrapped(words, directories, assignments, why)
        del words[:length]
        why = _take_options(name, wrapper, words, directories)
        if strict and why:
            return Unwrapped(words, directories, assignments, why)
    return Unwrapped(words, directories, assignments)


def relayed_command(argv: Sequence[str]) -> list[str]:
    """The command a relay starts as written, its own options taken off: ``xargs``'s, ``parallel``'s, ``find -exec``'s.

    The relay appends words it reads at run time, so this is the start of what runs, never all of it.
    """
    name = PurePath(argv[0]).name if argv else ""
    if (wrapper := WRAPPERS.get(name)) is not None and wrapper.relays:
        rest = list(argv[1:])
        _take_options(name, wrapper, rest, [])
        return rest
    runner = next((index for index, word in enumerate(argv) if word in FIND_RUNNERS), None) if name == "find" else None
    if runner is None:
        return []
    started = list(argv[runner + 1 :])
    return started[: next((index for index, word in enumerate(started) if word in _FIND_RUNNER_ENDS), len(started))]


def program_and_directories(argv: list[str]) -> tuple[list[str], list[str]]:
    """*argv* with leading assignments and wrappers removed, and the directories those wrappers run it in."""
    unwrapped = unwrap(argv)
    return unwrapped.program, unwrapped.directories


def program_argv(argv: list[str]) -> list[str]:
    """*argv* with leading assignments and wrapper commands (``env``, ``timeout``, ``uv run``) removed."""
    return unwrap(argv).program


def _shell_command_string(args: list[str]) -> str | None:
    """The script a shell runs from ``-c`` — also clustered, as ``/bin/zsh -lc '<cmd>'``."""
    reads_string = False
    rest = list(args)
    while rest and rest[0][:1] in {"-", "+"} and rest[0] not in {"-", "--"}:
        option = rest.pop(0)
        if (option[1:] in {"o", "O"} or option in _SHELL_LONG_OPTIONS_WITH_VALUE) and rest:
            rest.pop(0)
        elif not option.startswith("--") and "c" in option[1:]:
            reads_string = True
    if rest[:1] == ["--"]:
        rest.pop(0)
    return rest[0] if reads_string and rest else None


def wrapper_script(argv: list[str]) -> str | None:
    """The ``-c`` script when *argv* is a shell invocation, else ``None``."""
    program = program_argv(argv)
    if program and PurePath(program[0]).name in SHELLS:
        return _shell_command_string(program[1:])
    return None


def reads_stdin_script(argv: list[str]) -> bool:
    """Whether *argv* runs its standard input as commands: a shell given no script, or ``source`` of standard input."""
    program = program_argv(argv)
    name = PurePath(program[0]).name if program else ""
    operands = [word for word in program[1:] if not word.startswith(("-", "+"))]
    if name in SHELLS:
        return wrapper_script(argv) is None and (not operands or operands[0] in STDIN_SCRIPTS or "-s" in program[1:])
    return program[:1] in (["source"], ["."]) and operands[:1] != [] and operands[0] in STDIN_SCRIPTS
