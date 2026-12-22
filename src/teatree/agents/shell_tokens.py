"""The strict tokens of a shell command: the one tokenizer the screens read parts, redirects and here-documents with."""

from collections.abc import Iterator, Sequence
from dataclasses import dataclass

from teatree.hooks._shell_lexer import (
    OPERATOR_CHARS,
    QUOTES,
    WORD_BREAKS,
    ShellWordError,
    read_shell,
    shell_tokens,
    without_comments,
)

__all__ = [
    "HEADERS",
    "QUOTES",
    "REPEATING_WORDS",
    "RESERVED_WORDS",
    "WORD_BREAKS",
    "WRAPPING_WORDS",
    "Compound",
    "compound_tails",
    "may_substitute",
    "shell_tokens",
    "substitutions",
    "uses_control_flow",
    "without_comments",
    "without_reserved_words",
]

#: The words the shell reads as its grammar where a command starts, not as the program of the command.
RESERVED_WORDS = frozenset(
    {"!", "{", "}", "if", "then", "else", "elif", "fi", "do", "done", "while", "until", "esac", "[[", "]]"}
    | {"for", "select", "case", "function", "coproc", "time", "builtin"}
)
#: Reserved words whose next word is a name the shell sets, not a command.
HEADERS = frozenset({"for", "select", "case"})
#: Words that run what follows again or later: a loop, a group or a function.
REPEATING_WORDS = frozenset({"for", "while", "until", "select", "do", "done", "{", "}", "function"})
_DO = "do"
#: Words that open a loop, a function or a case where a command starts: shapes the screen does not read.
_COMPOUND_WORDS = frozenset({"for", "while", "until", "select", "do", "done", "case", "function"})
_FUNCTION = "function"
#: Reserved words that shape control flow; ``time`` and ``builtin`` only wrap the command after them.
#: The reserved words that only wrap the command after them; :data:`teatree.agents.shell_wrapper.WRAPPERS` unwraps them.
WRAPPING_WORDS = frozenset({"time", "builtin"})
_CONTROL_FLOW_WORDS = RESERVED_WORDS - WRAPPING_WORDS
_OPEN_SUBSTITUTION = "$("
_BACKTICK = "`"
_OPEN_PAREN = "("
_CLOSE_PAREN = ")"
_PARENTHESES = frozenset("()")


def without_reserved_words(words: Sequence[str]) -> list[str]:
    """*words* of one command from its program on: a loop header leaves the name it sets, as an assignment.

    A header whose ``do`` shares its line leaves the loop's first command instead.
    """
    kept = list(words)
    while kept and kept[0] in RESERVED_WORDS:
        head = kept.pop(0)
        if head in HEADERS and _DO in kept:
            kept = kept[kept.index(_DO) + 1 :]
        elif head in HEADERS:
            return [f"{kept[0]}="] if head != "case" and kept else []
        if head == "function" or (head, kept[1:2]) == ("coproc", ["{"]) or (head, kept[:1]) == ("time", ["-p"]):
            del kept[:1]
    return kept


def substitutions(text: str) -> list[str] | None:
    """The text of each outermost ``$(...)`` and backtick substitution in *text*, comments left out, nesting read.

    The shell runs these before the rest. Inside double quotes a ``'`` is a plain character and substitutions still
    run. ``None`` when a quote or a substitution is never closed: the text cannot be read, so it is held.
    """
    try:
        return read_shell(text).substitutions
    except ShellWordError:
        return None


def may_substitute(text: str) -> bool:
    """Whether *text* holds a ``$(`` or a backtick, which an unquoted here-document body runs before it is read."""
    return _OPEN_SUBSTITUTION in text or _BACKTICK in text


@dataclass(frozen=True, slots=True)
class Compound:
    """A loop, a case or a function definition: whether it *defines* a function, and the text from where it starts."""

    defines: bool
    tail: str


def compound_tails(command: str) -> list[Compound]:
    """The first loop or ``case``, and the first function definition, of *command*, each with the words from its start.

    A loop or a case starts at its keyword (``do`` and ``done`` count where a command starts); a function at its name
    before ``( )``, or at ``function``. The words are joined with spaces, quotes already read.
    """
    words = [piece for word in (shell_tokens(command) or []) for piece in _parens_apart(word)]
    found: dict[bool, Compound] = {}
    for index, (word, at_start) in enumerate(_with_starts(words)):
        named = word == _OPEN_PAREN and words[index + 1 : index + 2] == [_CLOSE_PAREN] and index > 0
        if named and words[index - 1] != "$" and not set(words[index - 1]) <= OPERATOR_CHARS:
            found.setdefault(True, Compound(defines=True, tail=" ".join(words[index - 1 :])))
        elif at_start and word in _COMPOUND_WORDS:
            defines = word == _FUNCTION
            found.setdefault(defines, Compound(defines=defines, tail=" ".join(words[index:])))
    return [found[kind] for kind in (False, True) if kind in found]


def uses_control_flow(command: str) -> bool:
    """Whether *command* uses the shell's grammar beyond plain commands.

    A reserved word where a command starts, or a function definition.
    """
    words = shell_tokens(command) or []
    starts = any(at_start and word in _CONTROL_FLOW_WORDS for word, at_start in _with_starts(words))
    return starts or any(compound.defines for compound in compound_tails(command))


def _with_starts(words: Sequence[str]) -> Iterator[tuple[str, bool]]:
    """Each word, and whether it starts a command: after an operator, or after a reserved word that started one."""
    at_start = True
    for word in words:
        yield word, at_start
        at_start = set(word) <= OPERATOR_CHARS or (at_start and word in RESERVED_WORDS)


def _parens_apart(word: str) -> list[str]:
    """A token of parentheses only, one parenthesis each, so ``f()(`` reads as a definition."""
    return list(word) if word and set(word) <= _PARENTHESES else [word]
