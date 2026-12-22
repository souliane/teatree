"""The shell structure the foreign-branch push gate must see before it may judge.

The gate used to read a command as one flat token list, so a real newline, a
backslash-newline continuation, a ``{ }`` group, a control word, a redirection,
a ``bash -lc`` cluster, a ``timeout`` wrapper and a ``#`` comment each hid a
real push from it — measured over five weeks of traffic, 194 of 329 real pushes
were invisible.

Mechanics only, no policy: this leaf answers "what did the shell actually run,
and what could I not read", and the gate decides what to do with each answer.
Same split as :mod:`foreign_branch_push_git`.

Flattening is deliberately narrow. Only what shell semantics make CERTAIN is
resolved; a wrapper whose argv shape would need its own option table (``sudo``,
``xargs``, ``env -i``) is left unresolved for the gate to refuse, because a rule
that guesses is a rule that judges the wrong branch.

Cold-import safe at module top: stdlib plus one dependency-free sibling.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from importlib import import_module
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Final

from hooks.scripts.teatree_src import teatree_src_on_path

if TYPE_CHECKING:
    from teatree.hooks._shell_lexer import ShellInput

_ENV_ASSIGNMENT_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\+?=")
_CONTINUATION_RE: Final[re.Pattern[str]] = re.compile(r"\\\n")
_GIT_WORD_RE: Final[re.Pattern[str]] = re.compile(r"\bgit\b")
_PUSH_WORD_RE: Final[re.Pattern[str]] = re.compile(r"\bpush\b")

SHELL_WRAPPERS: Final[frozenset[str]] = frozenset({"bash", "sh", "zsh", "dash", "ksh"})

# Prefixes that run the NEXT word rather than being the command themselves.
_WRAPPER_LEADERS: Final[frozenset[str]] = frozenset(
    {"command", "env", "exec", "nohup", "time", "stdbuf", "nice", "sudo"}
)
# Shell keywords that introduce a command rather than being one.
_CONTROL_WORDS: Final[frozenset[str]] = frozenset(
    {
        "{",
        "}",
        "(",
        ")",
        "!",
        "if",
        "then",
        "else",
        "elif",
        "fi",
        "while",
        "until",
        "do",
        "done",
        "case",
        "esac",
        "coproc",
    }
)
# ``timeout`` is the only arity-aware leader: real traffic wraps pushes in it 91
# times and in nothing else, so no other wrapper earns an option table.
_TIMEOUT_VALUE_FLAGS: Final[frozenset[str]] = frozenset({"-s", "-k", "--signal", "--kill-after"})

FORCE_FLAGS: Final[frozenset[str]] = frozenset({"-f", "--force", "--force-with-lease", "--force-if-includes"})
_SHORT_CLUSTER_LENGTH: Final[int] = 3


@dataclass(frozen=True, slots=True)
class Heredoc:
    """A heredoc body, its consumer and the rest of that consumer's pipeline.

    The words rather than the leader: a wrapper hands the body on to something
    else (``docker exec -i box sh``), and only the caller knows which of them
    EXECUTES it.
    """

    consumer: tuple[str, ...]
    body: str
    piped_to: tuple[tuple[str, ...], ...]
    compound_consumers: tuple[tuple[str, ...], ...]


@dataclass(frozen=True, slots=True)
class Flattened:
    """What the shell would run, plus whether the text could be lexed at all."""

    segments: tuple[tuple[str, ...], ...]
    # ``piped_after[i]`` is True iff a literal ``|`` (not ``;``/``&&``/a
    # newline) joins ``segments[i]`` to the one before it — the only join a
    # payload-less shell actually reads its predecessor's stdout through.
    piped_after: tuple[bool, ...]
    heredocs: tuple[Heredoc, ...]
    unparsable: bool


def flatten_command(command: str) -> Flattened:
    """*command* as executable segments, its heredocs kept aside for the caller."""
    with teatree_src_on_path():
        lexer = import_module("teatree.hooks.shell_tokens")
        try:
            shell = lexer.read_shell(command)
        except lexer.ShellWordError:
            return Flattened(segments=(), piped_after=(), heredocs=(), unparsable=True)
    return _flatten(shell)


def _flatten(shell: "ShellInput") -> Flattened:
    segments: list[tuple[str, ...]] = []
    piped: list[bool] = []
    documents = [
        Heredoc(
            tuple(past_leaders(document.consumer)),
            document.body.body.removesuffix("\n"),
            tuple(tuple(past_leaders(argv)) for argv in document.piped_to),
            tuple(tuple(past_leaders(argv)) for argv in document.compound_consumers),
        )
        for document in shell.document_commands()
    ]
    previous_pipes_stdout = False
    for segment in shell.command_segments():
        segments.append(segment.argv)
        piped.append(previous_pipes_stdout)
        previous_pipes_stdout = segment.pipes_stdout
    unparsable = False
    for script in shell.substitutions:
        nested = flatten_command(script)
        segments.extend(nested.segments)
        piped.extend(nested.piped_after)
        documents.extend(nested.heredocs)
        unparsable |= nested.unparsable
    return Flattened(tuple(segments), tuple(piped), tuple(documents), unparsable=unparsable)


def past_leaders(tokens: Sequence[str]) -> list[str]:
    """*tokens* with env assignments, control words and run-the-next-word wrappers dropped."""
    index = 0
    while index < len(tokens):
        word = tokens[index]
        if command_name(word) == "timeout":
            index = _past_timeout(tokens, index + 1)
        elif _ENV_ASSIGNMENT_RE.match(word) or word in _CONTROL_WORDS or command_name(word) in _WRAPPER_LEADERS:
            index += 1
        else:
            break
    return list(tokens[index:])


def shell_payload(tokens: Sequence[str], shell: int = 0) -> str:
    """The script the shell at index *shell* runs via ``-c``/``-lc``/``-ec``, or ``""``.

    The search starts AFTER the shell because a wrapper in front of it has a
    ``-c`` of its own: ``kubectl exec pod -c <container> -- sh -c '<script>'``
    would otherwise hand back the container name where the script should be. It
    stops at ``--`` for the same reason from the other side: what follows is
    positional, so ``sh -s -- -c foo`` runs STDIN and reading its ``-c`` as a
    payload would call an executed heredoc data.
    """
    for index in range(shell + 1, len(tokens) - 1):
        if tokens[index] == "--":
            return ""
        if tokens[index] == "-c" or short_cluster_has(tokens[index], "c"):
            return tokens[index + 1]
    return ""


def command_name(word: str) -> str:
    """*word*'s command name, keeping words :class:`PurePosixPath` reads as empty (``.``)."""
    return PurePosixPath(word).name or word


def names_git_push(tokens: Sequence[str]) -> bool:
    return any(command_name(word) == "git" for word in tokens) and "push" in tokens


def names_git_push_in_text(text: str) -> bool:
    return bool(_GIT_WORD_RE.search(text) and _PUSH_WORD_RE.search(text))


def _carries_force(tokens: Sequence[str]) -> bool:
    return has_flag(tokens, FORCE_FLAGS, "f") or any(token.startswith("+") for token in tokens)


def force_near_push(text: str) -> bool:
    """Whether a push named in *text* carries a force flag of its OWN.

    Scoped to the push's own words inside its own segment, falling back to its
    whole line where that line does not lex. A force refusal bypasses the shared
    fail-open chain every other refusal routes through, so what raises one is
    narrow: scanning all of *text* escalates on any unrelated ``+``-prefixed
    token (a diff body inside an executed heredoc), and scanning the whole
    segment reads the WRAPPER's flags (``docker compose -f <file>``, ``ssh -f``)
    as the push's. Lines are taken one at a time because a heredoc body carries
    its own delimiters, which ``flatten_command`` would strip as a heredoc.
    """
    for line in _CONTINUATION_RE.sub("", text).splitlines():
        flat = flatten_command(line)
        if flat.unparsable and names_git_push_in_text(line):
            return True
        if any(_carries_force(_push_words(part)) for part in flat.segments):
            return True
    return False


def _push_words(words: Sequence[str]) -> Sequence[str]:
    for index, word in enumerate(words):
        if command_name(word) == "git" and "push" in words[index + 1 :]:
            return words[index:]
    return []


def has_flag(args: Sequence[str], flags: frozenset[str], letter: str) -> bool:
    """Whether *args* carries one of *flags*, or a short cluster holding *letter*."""
    return any(
        arg in flags
        or any(arg.startswith(f"{flag}=") for flag in flags if flag.startswith("--"))
        or short_cluster_has(arg, letter)
        for arg in args
    )


def short_cluster_has(arg: str, letter: str) -> bool:
    """Whether *arg* is a clustered short-flag group carrying *letter* (``-fu``)."""
    if not arg.startswith("-") or arg.startswith("--") or len(arg) < _SHORT_CLUSTER_LENGTH:
        return False
    return letter in arg[1:]


def _past_timeout(tokens: Sequence[str], index: int) -> int:
    while index < len(tokens) and tokens[index].startswith("-"):
        index += 2 if tokens[index] in _TIMEOUT_VALUE_FLAGS else 1
    return index + 1 if index < len(tokens) else index
