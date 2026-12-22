"""Action-aware detection of a forge CLI subcommand invoked as an executed program.

A forge subcommand phrase (``gh pr merge``, ``glab mr create``) appears in plenty of text
that never runs it — a heredoc body, a quoted ``echo`` operand, a ``#`` comment. Matching
the phrase as a SUBSTRING blocks those too (the content-not-action over-block class),
so the raw-MERGE and raw-CREATE detectors both ask the narrower question: is the subcommand
the EXECUTED PROGRAM of a command segment?

One implementation answers it for both, keyed on a per-caller ``{program: (subword, …)}``
table, so the two gates can never drift on which invocation forms they recognise. It errs
toward BLOCK: a leading ``NAME=val`` env run, a known argv wrapper, a path-qualified program
word, shell grouping/compound keywords, and command substitutions are all descended through,
so any plausible invocation fires. Only a heredoc body (stripped), a comment (dropped by the
lexer), and a quoted-string operand (a non-command-position token) pass. A substitution runs
wherever bash expands one: unquoted, in double quotes, and in a heredoc whose delimiter is unquoted.

Stdlib-only apart from the sibling lexer and the program-start reading, so Lane B and the cold
PreToolUse subprocess can both import it.
"""

import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass

from teatree.hooks._program_start import program_start, split_option
from teatree.hooks._shell_lexer import read_shell, split_commands, split_words

# The gh/glab HTTP-method flag, both empirically-valid forms: spaced/``=`` (``-X PUT``,
# ``--method=POST``) and the no-space pflag shorthand (``-XPUT``, a real override that the
# spaced-only pattern missed). Consumers flatten the two groups and keep last-wins semantics.
_METHOD_FLAG_RE = re.compile(r"(?:-X|--method)[\s=]+['\"]?([A-Za-z]+)\b|(?<=-X)([A-Za-z]+)\b")
_BODY_FLAG_RE = re.compile(r"(?:^|\s)(?:--(?:field|raw-field|input|data)\b|-[fFd])")

# ``gh``/``glab api`` options that take the next word as their value, and those among them
# that carry a request body (which makes the forge default the method to POST).
_API_VALUE_OPTIONS: frozenset[str] = frozenset(
    {
        "-X",
        "--method",
        "-H",
        "--header",
        "-f",
        "-F",
        "--field",
        "--raw-field",
        "--input",
        "-d",
        "--data",
        "-q",
        "--jq",
        "-t",
        "--template",
        "-p",
        "--preview",
        "--hostname",
        "--cache",
        "--output",
    }
)
_API_BODY_OPTIONS: frozenset[str] = frozenset({"-f", "-F", "--field", "--raw-field", "--input", "-d", "--data"})
_FORGE_PROGRAMS: frozenset[str] = frozenset({"gh", "glab"})

# A ``gh``/``glab api`` REST call — the out-of-band mutation surface both gates watch.
GLAB_GH_API_RE = re.compile(r"\b(?:glab|gh)\s+api\b")


def effective_method_is_write(command: str) -> bool:
    """Whether a gh/glab REST command's EFFECTIVE HTTP method is a write (not GET).

    The LAST ``-X``/``--method`` value wins; with no method flag the forge defaults to POST
    when a body/field flag is present, else GET. A GET is the only read.
    """
    methods = [m.upper() for pair in _METHOD_FLAG_RE.findall(command) for m in pair if m]
    if methods:
        return methods[-1] != "GET"
    return bool(_BODY_FLAG_RE.search(command))


def basename(word: str) -> str:
    """The final path component of a program word (``/usr/bin/gh`` → ``gh``)."""
    return word.rsplit("/", 1)[-1]


def strip_heredoc_bodies(command: str) -> str:
    pieces: list[str] = []
    end = 0
    for body in read_shell(command).documents.values():
        pieces.append(command[end : body.start])
        end = body.terminator
    return "".join(pieces) + command[end:]


def command_substitution_bodies(command: str) -> list[str]:
    return read_shell(command).substitutions


def program_words(segment_words: list[str]) -> list[str]:
    """Return the words from the program word onward, as :func:`_program_start.program_start` finds it.

    ``env -S <string>`` executes the command that string splits into, so it is spliced in and
    walked in turn. The first remaining word is the executed program; the basename test is
    applied by the caller.
    """
    start = program_start(segment_words)
    if start.split_string is not None:
        return program_words(split_words(start.split_string) + segment_words[start.index :])
    return segment_words[start.index :]


def segment_word_lists(command: str) -> list[list[str]]:
    """Lex *command* into per-segment WORD-value lists (comments and quotes resolved)."""
    return [[token.value for token in segment] for segment in split_commands(read_shell(command).hook_tokens())]


def invokes_forge_subcommand(command: str, subwords: Mapping[str, tuple[str, ...]]) -> bool:
    """Whether *command* INVOKES one of *subwords*' forge subcommands as an executed program.

    *subwords* maps a forge program (``gh``, ``glab``) to the subcommand words that must
    follow it (``("pr", "merge")``), so one traversal serves every gate keyed on this shape.
    """
    return bool(forge_subcommand_argvs(command, subwords))


def forge_subcommand_argvs(command: str, subwords: Mapping[str, tuple[str, ...]]) -> list[list[str]]:
    """The argv after the subcommand words, for every EXECUTED invocation of one of *subwords*."""
    return [
        words[1 + len(expected) :]
        for words in forge_program_argvs(command, subwords.keys())
        if tuple(words[1 : 1 + len(expected := subwords[basename(words[0])])]) == expected
    ]


def forge_program_argvs(command: str, programs: Collection[str]) -> list[list[str]]:
    """The words from the program word on, for every EXECUTED command segment whose program is one of *programs*."""
    if not command:
        return []
    argvs = [
        words
        for segment in segment_word_lists(command)
        if (words := program_words(list(segment))) and basename(words[0]) in programs
    ]
    for body in command_substitution_bodies(command):
        argvs.extend(forge_program_argvs(body, programs))
    return argvs


@dataclass(frozen=True, slots=True)
class ApiCall:
    """One ``gh``/``glab api`` invocation, read from its argv rather than from the raw text."""

    endpoint: str | None
    method: str | None
    has_body: bool

    @property
    def is_write(self) -> bool:
        """The last explicit method wins; with none, a body makes the forge default to POST."""
        return self.method != "GET" if self.method else self.has_body


def forge_api_calls(command: str) -> list[ApiCall]:
    """Every ``gh``/``glab api`` call *command* EXECUTES — at a command position or in a substitution.

    Text that only mentions an API call (a quoted operand, a heredoc body, a comment) is not
    one, so it yields nothing.
    """
    calls = [
        _parse_api_argv(words[2:])
        for segment in segment_word_lists(command)
        if _is_forge_api(words := program_words(list(segment)))
    ]
    for body in command_substitution_bodies(command):
        calls.extend(forge_api_calls(body))
    return calls


def _is_forge_api(words: list[str]) -> bool:
    return words[1:2] == ["api"] and basename(words[0]) in _FORGE_PROGRAMS


def _parse_api_argv(argv: list[str]) -> ApiCall:
    endpoint: str | None = None
    method: str | None = None
    has_body = False
    words = iter(argv)
    for word in words:
        name, value = split_option(word)
        if name is None:
            endpoint = endpoint or word
            continue
        if value is None and name in _API_VALUE_OPTIONS:
            value = next(words, "")
        if name in {"-X", "--method"}:
            method = (value or "").upper()
        elif name in _API_BODY_OPTIONS:
            has_body = True
    return ApiCall(endpoint=endpoint, method=method, has_body=has_body)


__all__ = [
    "GLAB_GH_API_RE",
    "ApiCall",
    "basename",
    "command_substitution_bodies",
    "effective_method_is_write",
    "forge_api_calls",
    "forge_program_argvs",
    "forge_subcommand_argvs",
    "invokes_forge_subcommand",
    "program_words",
    "segment_word_lists",
    "strip_heredoc_bodies",
]
