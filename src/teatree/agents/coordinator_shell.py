"""A strict reader for the shell commands the coordinator may run.

It accepts a small, fully resolvable subset and refuses everything else with the reason: simple commands
joined by `|`, `&&`, `||`, `;` or a newline, whose words are literal text. A word that needs the shell to
work out its value (a variable, a substitution, a glob, a brace, a backslash, a tilde form other than a
leading `~/`), control flow, subshells, groups, `!`, background `&`, here-documents and any redirection other
than to `/dev/null` or `2>&1` are refused, so nothing past this reader is ever a guess.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass

from teatree.agents.shell_tokens import without_reserved_words
from teatree.agents.shell_wrapper import program_argv
from teatree.hooks._shell_lexer import ShellWordError, Token, TokenKind, WordReader, read_shell

Simple = tuple[str, ...]

_GLOB = frozenset("*?[]")
_SEPARATORS = frozenset({";", "\n", "&&", "||", "|"})
_NULL = "/dev/null"
_WORD_REFUSED = {
    "$": "it uses a variable, a command substitution or an arithmetic expansion; write the literal value",
    "`": "it uses a backtick command substitution",
    "\\": "it uses a backslash escape; single-quote the pattern and use [[:space:]] instead of \\s",
    "(": "it uses a subshell or a process substitution; chain the commands with && or a pipe, no parentheses",
    ")": "it uses a subshell or a process substitution; chain the commands with && or a pipe, no parentheses",
    "{": "it uses a brace group or a brace expansion",
    "}": "it uses a brace group or a brace expansion",
    "!": "it negates or expands history",
    "#": "it carries a comment",
}


@dataclass(frozen=True, slots=True)
class Unresolvable:
    """The command cannot be read statically; *why* is what the model is told."""

    why: str


class _Reader:
    def __init__(self, text: str, *, allow_redirects: bool = True) -> None:
        self.text = text
        self.allow_redirects = allow_redirects
        self.pos = 0

    def read(self) -> list[Simple] | Unresolvable:
        try:
            shell = read_shell(self.text)
            if shell.comments:
                return Unresolvable(_WORD_REFUSED["#"])
            return self._commands(shell.tokens)
        except ShellWordError as exc:
            return Unresolvable(str(exc))

    def _commands(self, tokens: list[Token]) -> list[Simple] | Unresolvable:
        commands: list[Simple] = []
        words: list[str] = []
        redirect = ""
        end = 0
        for token in tokens:
            self._check_gap(end, token.start)
            end = token.start + len(token.raw)
            if token.kind is TokenKind.WORD:
                self._word(token)
                if redirect:
                    if not self._target(token, redirect):
                        return Unresolvable("it redirects to or from a file other than /dev/null")
                    redirect = ""
                elif not (token.raw.isdigit() and self.text.startswith(("<", ">"), end)):
                    words.append(token.value)
            elif token.value in _SEPARATORS and not redirect:
                if words:
                    commands.append(tuple(words))
                    words = []
            elif token.value in {"<", ">", ">&", "&>"} and self.allow_redirects and not redirect:
                redirect = token.value
            else:
                return self._operator_refusal(token.value)
        if redirect:
            return Unresolvable("its redirect needs a target")
        self._check_gap(end, len(self.text))
        return [*commands, *((tuple(words),) if words else ())]

    def _check_gap(self, start: int, end: int) -> None:
        if "\\" in self.text[start:end]:
            raise ShellWordError(_WORD_REFUSED["\\"])

    def _word(self, token: Token) -> None:
        self.pos = token.start
        end = token.start + len(token.raw)
        WordReader(lambda pos: pos == end, check=self._check_literal).read(self.text, self.pos)

    def _target(self, token: Token, redirect: str) -> bool:
        if redirect == ">&":
            return token.raw in {"1", "2"} and self.text[: token.start].endswith(">&")
        return token.value == _NULL

    def _operator_refusal(self, op: str) -> Unresolvable:
        if op in {"(", ")"}:
            return Unresolvable(_WORD_REFUSED[op])
        if op == "|&":
            return Unresolvable("it pipes the error stream, which this reader does not resolve")
        if op == "&":
            return Unresolvable("it runs something in the background")
        if not self.allow_redirects:
            return Unresolvable("it redirects input or output, which this run may not")
        return Unresolvable("it uses a here-document, an append or an unsupported operator")

    def _check_literal(self, pos: int, quote: str) -> None:
        char = self.text[pos]
        if quote == "'" or (quote == '"' and char not in {"$", "`", "\\"}):
            return
        if char in _WORD_REFUSED:
            raise ShellWordError(_WORD_REFUSED[char])
        if char in _GLOB:
            reason = "it uses a glob; single-quote the pattern, and quote --include='*.py', or name the exact path"
            raise ShellWordError(reason)
        if char == "~" and pos == self.pos and self.text[pos + 1 : pos + 2] not in {"", "/"}:
            reason = "it uses a tilde form other than ~/"
            raise ShellWordError(reason)


def read_simple_commands(command: str, *, allow_redirects: bool = True) -> list[Simple] | Unresolvable:
    """The simple commands in *command*, or why it cannot be read statically; *allow_redirects* False refuses any."""
    return _Reader(command, allow_redirects=allow_redirects).read()


#: The builtins that move the shell to a directory the command names.
DIRECTORY_MOVES = frozenset({"cd", "pushd"})
#: Directory builtins whose target the reader cannot see.
UNPLACED_MOVES = frozenset({"popd", "dirs"})
#: What makes a word something other than the literal path it spells; a brace counts only as an expansion.
NOT_LITERAL = frozenset("$`*?[\\~")
_BRACE_EXPANSION = re.compile(r"\{[^{}]*(?:,|\.\.)[^{}]*\}")
CDPATH = "CDPATH"
_CDPATH_NAME = CDPATH.casefold()
#: Variables that would move a ``cd`` to a bare name elsewhere than the shell screen reads it; no run starts with one.
SHELL_READING_NAMES = frozenset({CDPATH})
#: Builtins that set a variable by a name the text need not show.
_NAME_SETTERS = frozenset({"eval", "source", ".", "export", "declare", "typeset", "readonly", "local", "read"})
_NAME_SETTERS |= {"mapfile", "readarray", "getopts", "let"}
_PRINTF = "printf"
_PRINTF_TO_VARIABLE = "-v"
_PROCESS_SUBSTITUTIONS = ("<(", ">(")
#: A piece of text that may name a path: what lies between blanks, quotes, separators, commas and equal signs.
PATH_PIECE = re.compile(r"[^\s'\"`;|&()<>,=]+")
_BARE_NAME = Unresolvable("cd to a bare name may be found through CDPATH; write ./name or the absolute path")


_PUSHD = "pushd"
_CD_OPTIONS = frozenset("LPe@")
_END_OF_OPTIONS = "--"
_PREVIOUS_DIRECTORY = "-"
_HOME = "~"


def is_literal_path(word: str) -> bool:
    """Whether *word* is the path it spells: nothing the shell works out at run time, ``~`` only as the leading home."""
    rest = word[1:] if word == _HOME or word.startswith(f"{_HOME}/") else word
    return not NOT_LITERAL & set(rest) and _BRACE_EXPANSION.search(rest) is None


def without_shell_reading_names(env: Mapping[str, str]) -> dict[str, str]:
    """*env* without the variables that would move a ``cd`` to a bare name elsewhere than the screen reads it."""
    return {name: value for name, value in env.items() if name not in SHELL_READING_NAMES}


def may_set_cdpath(command: str) -> bool:
    """Whether *command* may give ``CDPATH`` a value: only then may a ``cd`` to a bare name land elsewhere.

    It names it in any spelling, quotes and escapes removed, or runs a builtin that sets a variable by a name the text
    need not show (``eval``, ``source``, ``export``, ``read``, ``printf -v`` and the like); a call whose words cannot be
    read, or that hands a process substitution's output to a word, may.
    """
    try:
        shell = read_shell(command)
    except ShellWordError:
        return True
    words = [token.value for token in shell.tokens]
    if any(_CDPATH_NAME in word.casefold() for word in (command, *words)) or any(
        token.raw.startswith(_PROCESS_SUBSTITUTIONS) for token in shell.tokens
    ):
        return True
    programs = (program_argv(without_reserved_words(segment.argv)) for segment in shell.command_segments())
    return any(argv and _sets_a_name(argv) for argv in programs)


def _sets_a_name(argv: list[str]) -> bool:
    return argv[0] in _NAME_SETTERS or (argv[0] == _PRINTF and _PRINTF_TO_VARIABLE in argv[1:])


def cd_target(argv: Simple, *, cdpath: bool = False) -> str | Unresolvable:
    """The directory a ``cd`` or ``pushd`` moves to, as written; one the reader cannot place by itself is unresolvable.

    ``cd -`` goes back to a directory the reader never saw and ``pushd`` alone or with ``+N`` turns the directory
    stack. A bare name is a directory below where the move runs: a run starts with no ``CDPATH`` (its sandbox
    clears it), so only a command that names it (*cdpath*) may find the name elsewhere,
    and there it is refused, to be written as an absolute path or one starting with ``./``. Only a literal path is a
    target: one the shell works out at run time, a pattern or an escape is refused, and ``~`` is the leading home.
    """
    words = _cd_words(argv)
    if isinstance(words, Unresolvable):
        return words
    target = words[0] if words else _HOME
    if not is_literal_path(target):
        return Unresolvable("cd to a directory the shell works out at run time; cd to the literal path")
    if target == _PREVIOUS_DIRECTORY:
        return Unresolvable("cd - goes back to a directory this reader cannot see; cd to the path itself")
    return target if _placed(target) or not cdpath else _BARE_NAME


def bare_move(argv: Simple) -> str | None:
    """The bare name a ``cd`` or ``pushd`` goes to, which ``CDPATH`` may find anywhere; ``None`` for any other move."""
    words = _cd_words(argv)
    target = words[0] if isinstance(words, list) and words else ""
    return (
        target if target and is_literal_path(target) and target != _PREVIOUS_DIRECTORY and not _placed(target) else None
    )


def _placed(target: str) -> bool:
    return target.startswith(("/", _HOME)) or target.split("/", 1)[0] in {".", ".."}


def _cd_words(argv: Simple) -> list[str] | Unresolvable:
    words = list(argv[1:])
    if argv[0].rsplit("/", 1)[-1] == _PUSHD and (not words or words[0][:1] in {"+", "-"}):
        return Unresolvable("pushd turns the directory stack to a place this reader cannot see; cd to the path itself")
    while words and words[0].startswith("-") and words[0] != _PREVIOUS_DIRECTORY:
        option = words.pop(0)
        if option == _END_OF_OPTIONS:
            break
        if not set(option[1:]) <= _CD_OPTIONS:
            return Unresolvable(f"cd {option} is not an option this reader knows")
    return Unresolvable("cd takes one directory") if len(words) > 1 else words
