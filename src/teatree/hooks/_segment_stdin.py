"""The text a teatree CLI call given a ``-`` text reads, taken from what feeds that call alone.

Its own last standard-input redirect, here-string or here-document decides; without one, the
``printf``/``echo``/``cat`` writer piped straight into it does, when its output is its plain words.
Anything unreadable, formatted or expanded at run time is the fail-closed marker.
"""

from itertools import pairwise
from pathlib import Path, PurePosixPath
from typing import Final

from teatree.hooks._parser_primitives import FAIL_CLOSED_SENTINEL, read_file_arg
from teatree.hooks._shell_lexer import CommandSegment, HeredocBody, ShellInput, Token, TokenKind, read_shell
from teatree.hooks.forge_subcommand import program_words
from teatree.hooks.gate_bypass_invocation import teatree_arguments
from teatree.utils.stdin_text import STDIN, argv_reads_stdin

_STDIN_FD: Final[str] = "0"
_FILE: Final[str] = "<"
_HERE_STRING: Final[str] = "<<<"
_HEREDOCS: Final[frozenset[str]] = frozenset({"<<", "<<-"})
#: ``<&N`` and ``<>``: standard input taken from another descriptor or opened for writing too.
_UNREAD_INPUTS: Final[frozenset[str]] = frozenset({"<&", "<>"})
_TEXT_WRITERS: Final[frozenset[str]] = frozenset({"printf", "echo"})
_CAT: Final[str] = "cat"
_FORMATTING: Final[frozenset[str]] = frozenset({"%", "\\"})
_NOT_A_PATH: Final[tuple[str, ...]] = ("<", ">", "&", "(")


def t3_stdin_texts(command: str, base: Path | None) -> list[str]:
    feeds = _Feeds(read_shell(command), base)
    segments = feeds.shell.command_segments()
    texts: list[str] = []
    for index, segment in enumerate(segments):
        if not _reads_stdin_text(segment):
            continue
        source = feeds.own(segment)
        if source is None and index and segments[index - 1].pipes_stdout:
            source = feeds.written(segments[index - 1])
        texts.append(FAIL_CLOSED_SENTINEL if source is None else source)
    return texts


def _reads_stdin_text(segment: CommandSegment) -> bool:
    return any(argv_reads_stdin(args) for args in teatree_arguments(program_words(list(segment.argv))))


class _Feeds:
    def __init__(self, shell: ShellInput, base: Path | None) -> None:
        self.shell = shell
        self.base = base
        self.documents = {shell.tokens[index - 1].start: body for index, body in shell.documents.items()}
        self.descriptors = {
            operator.start: number.raw
            for number, operator in pairwise(shell.tokens)
            if number.kind is TokenKind.WORD
            and number.raw.isdigit()
            and operator.kind is TokenKind.OP
            and number.start + len(number.raw) == operator.start
        }

    def own(self, segment: CommandSegment) -> str | None:
        source: str | None = None
        for redirect in segment.redirects:
            operator = redirect.operator
            if self.descriptors.get(operator.start, _STDIN_FD) != _STDIN_FD:
                continue
            if operator.value == _FILE:
                source = self._file(redirect.operand)
            elif operator.value == _HERE_STRING:
                source = _literal(redirect.operand)
            elif operator.value in _HEREDOCS:
                source = _heredoc(self.documents.get(operator.start))
            elif operator.value in _UNREAD_INPUTS:
                source = FAIL_CLOSED_SENTINEL
        return source

    def written(self, writer: CommandSegment) -> str:
        if not writer.words:
            return FAIL_CLOSED_SENTINEL
        name, operands = PurePosixPath(writer.words[0].value).name, list(writer.words[1:])
        if name in _TEXT_WRITERS:
            return _written(name, operands)
        if name != _CAT:
            return FAIL_CLOSED_SENTINEL
        own = self.own(writer)
        stdin = FAIL_CLOSED_SENTINEL if own is None else own
        inputs = [word for word in operands if word.value == STDIN or not word.value.startswith("-")]
        texts = [stdin if word.value == STDIN else self._file(word) for word in inputs] or [stdin]
        return FAIL_CLOSED_SENTINEL if FAIL_CLOSED_SENTINEL in texts else "\n".join(texts)

    def _file(self, word: Token | None) -> str:
        if word is None or word.expands or word.raw.startswith(_NOT_A_PATH):
            return FAIL_CLOSED_SENTINEL
        text = read_file_arg(word.value, self.base)
        return FAIL_CLOSED_SENTINEL if text is None else text


def _written(name: str, operands: list[Token]) -> str:
    if any(word.expands for word in operands):
        return FAIL_CLOSED_SENTINEL
    values = [word.value for word in operands]
    if name == "printf":
        match values:
            case [text] if not _FORMATTING & set(text):
                return text
            case ["%s", text]:
                return text
            case _:
                return FAIL_CLOSED_SENTINEL
    plain = not any(value.startswith("-") or "\\" in value for value in values)
    return " ".join(values) if plain else FAIL_CLOSED_SENTINEL


def _literal(word: Token | None) -> str:
    return FAIL_CLOSED_SENTINEL if word is None or word.expands else word.value


def _heredoc(body: HeredocBody | None) -> str:
    if body is None or (not body.quoted and ("$" in body.body or "`" in body.body)):
        return FAIL_CLOSED_SENTINEL
    return body.body
