"""Shell word decoding, POSIX argument lists and command tokens with their original spelling."""

import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field

from teatree.hooks._shell_input import (
    CommandSegment,
    DocumentCommand,
    HeredocBody,
    ShellInput,
    Token,
    TokenKind,
    is_command_separator,
    split_commands,
)
from teatree.hooks._shell_word import ShellWordError, WordReader

__all__ = [
    "QUOTES",
    "WORD_BREAKS",
    "CommandSegment",
    "DocumentCommand",
    "HeredocBody",
    "ShellInput",
    "ShellWordError",
    "Token",
    "TokenKind",
    "WordReader",
    "is_command_separator",
    "live_substitution_starts",
    "raw_substitution_sees_live",
    "read_shell",
    "shell_tokens",
    "split_commands",
    "split_words",
    "tokenize",
    "unreadable_reason",
    "without_comments",
]

QUOTES = frozenset("'\"")
OPERATOR_CHARS = frozenset("();<>|&")
#: The characters after which a ``#`` starts a word, and so a comment.
WORD_BREAKS = frozenset(" \t\n") | OPERATOR_CHARS


def live_substitution_starts(raw: str, openers: tuple[str, ...]) -> Iterator[int]:
    """Positions of expanding markers, in the coordinates of the original source."""
    if not any(marker in raw for marker in openers):
        return
    starts: list[int] = []
    _ShellReader(raw, expansion_start=starts.append).scan()
    yield from (start for start in starts if raw.startswith(openers, start))


def raw_substitution_sees_live(raw: str, openers: tuple[str, ...], report_from: int = 0) -> bool:
    """True iff a LIVE ``openers`` marker opens at or after ``report_from``.

    ``report_from`` narrows which markers are REPORTED, never which characters are walked -- a value-only
    slice of ``raw`` would lose the quote state opened before it.
    """
    return any(start >= report_from for start in live_substitution_starts(raw, openers))


_BACKTICK_ESCAPES = re.compile(r"\\([\\`$])")
_MAX_SUBSTITUTION_DEPTH = 32
_OPERATORS = (
    ";;&",
    "&>>",
    "<<<",
    "<<-",
    ";;",
    ";&",
    "&&",
    "||",
    "|&",
    "&>",
    "<<",
    "<&",
    "<>",
    ">>",
    ">&",
    ">|",
    ";",
    "&",
    "|",
    "(",
    ")",
    "<",
    ">",
)


def _operator_at(text: str, pos: int) -> str:
    if text[pos] not in OPERATOR_CHARS or text.startswith(("<(", ">("), pos):
        return ""
    return next(op for op in _OPERATORS if text.startswith(op, pos))


def _comment_end(text: str, start: int) -> int:
    end = text.find("\n", start)
    return len(text) if end < 0 else end


def _read_heredoc(text: str, start: int, delimiter: str, *, strip_tabs: bool, quoted: bool) -> tuple[int, int]:
    line = start
    logical_start = start
    pieces: list[str] = []
    while line < len(text):
        end = _comment_end(text, line)
        candidate = text[line:end].removesuffix("\r")
        escapes = len(candidate) - len(candidate.rstrip("\\"))
        if not quoted and end < len(text) and escapes % 2:
            pieces.append(candidate[:-1])
        else:
            pieces.append(candidate)
            logical = "".join(pieces)
            if (logical.lstrip("\t") if strip_tabs else logical) == delimiter:
                return logical_start, min(end + 1, len(text))
            pieces.clear()
            logical_start = end + 1
        line = end + 1
    reason = "it has an unfinished here-document"
    raise ShellWordError(reason)


@dataclass
class _ShellReader:
    text: str
    depth: int = 0
    preserve_substitution: bool = True
    result: ShellInput = field(default_factory=ShellInput)
    pending: list[tuple[int, bool]] = field(default_factory=list)
    delimiter_for: str = ""
    pos: int = 0
    bodies: list[str] = field(default_factory=list)
    expansion_start: Callable[[int], None] | None = None
    quote_span: Callable[[tuple[int, int]], None] | None = None
    document_span: Callable[[tuple[int, int, str]], None] | None = None

    def scan(self, *, nested: bool = False, detached_documents: bool = False) -> int:
        parens = 0
        while self.pos < len(self.text) and not (detached_documents and self.pending and self.text[self.pos] in "\r\n"):
            char = self.text[self.pos]
            if char in " \t":
                self.pos += 1
            elif self.text.startswith(("\\\n", "\\\r\n"), self.pos):
                self.pos += 3 if self.text[self.pos + 1] == "\r" else 2
            elif char == "#":
                end = _comment_end(self.text, self.pos)
                self.result.comments.append((self.pos, end))
                self.pos = end
            elif char in "\r\n":
                self._newline()
            elif self.text.startswith("((", self.pos) and self._at_command_position():
                self._arithmetic_command()
            elif op := _operator_at(self.text, self.pos):
                self._require_delimiter()
                if nested and op == ")" and parens == 0:
                    break
                parens += int(op == "(") - int(op == ")" and parens > 0)
                self.result.tokens.append(Token(op, TokenKind.OP, op, self.pos))
                self.pos += len(op)
                self.delimiter_for = op if op in {"<<", "<<-"} else ""
            else:
                self._word()
                if nested and self._ends_case_header():
                    reason = "it has a case command inside a substitution"
                    raise ShellWordError(reason)
        self._require_complete(nested=nested, detached_documents=detached_documents)
        return self.pos

    def _require_complete(self, *, nested: bool, detached_documents: bool) -> None:
        self._require_delimiter()
        if (self.pending and not detached_documents) or (nested and self.pos == len(self.text)):
            reason = "it has an unfinished here-document or substitution"
            raise ShellWordError(reason)

    def _ends_case_header(self) -> bool:
        tokens = reversed(self.result.tokens)
        end = next(tokens)
        if end.value != "in" or end.quoted:
            return False
        words = (token for token in tokens if token.value != "\n" or token.kind is TokenKind.WORD)
        subject = next(words, None)
        keyword = next(words, None)
        return bool(
            subject and subject.kind is TokenKind.WORD and keyword and keyword.value == "case" and not keyword.quoted
        )

    def _require_delimiter(self) -> None:
        if self.delimiter_for:
            reason = "its here-document needs a delimiter"
            raise ShellWordError(reason)

    def _at_command_position(self) -> bool:
        for token in reversed(self.result.tokens):
            if is_command_separator(token):
                return True
            if token.raw not in {"if", "elif", "then", "else", "while", "until", "do", "for", "{", "!"}:
                return False
        return True

    def _arithmetic_command(self) -> None:
        self._require_delimiter()
        start = self.pos
        self.pos = self._arithmetic_end(start + 2)
        self.result.tokens.append(
            Token(
                "((", TokenKind.WORD, self.text[start : self.pos], start, expands=True, substitutions=tuple(self.bodies)
            )
        )
        self.bodies.clear()

    def _word(self) -> None:
        read = WordReader(
            lambda pos: self.text[pos] in " \t\r\n" or bool(_operator_at(self.text, pos)),
            substitution=None if self.delimiter_for else self.read_substitution,
            preserve_substitution=self.preserve_substitution,
            parameter_start=self.expansion_start,
            quote_span=self.quote_span,
        ).read(self.text, self.pos)
        token = Token(
            read.value,
            TokenKind.WORD,
            self.text[self.pos : read.end],
            self.pos,
            read.quoted,
            read.expands,
            tuple(self.bodies),
        )
        self.bodies.clear()
        if self.delimiter_for:
            self.pending.append((len(self.result.tokens), self.delimiter_for == "<<-"))
            self.delimiter_for = ""
        self.result.tokens.append(token)
        self.pos = read.end

    def read_substitution(self, start: int) -> int:
        if self.expansion_start:
            self.expansion_start(start)
        if self.depth >= _MAX_SUBSTITUTION_DEPTH:
            reason = "its substitutions are nested too deeply"
            raise ShellWordError(reason)
        if self.text.startswith("$((", start):
            return self._arithmetic_end(start + 3)
        if self.text[start] == "`":
            body, end = self._backtick_body(start + 1)
        else:
            nested = _ShellReader(
                self.text,
                self.depth + 1,
                pos=start + 2,
                expansion_start=self.expansion_start,
                quote_span=self.quote_span,
                document_span=self.document_span,
            )
            end = nested.scan(nested=True)
            nested._capture_documents()
            body = self.text[start + 2 : end]
        self.bodies.append(body)
        return end + 1

    def _backtick_body(self, start: int) -> tuple[str, int]:
        end = start
        while end < len(self.text) and self.text[end] != "`":
            end += 2 if self.text[end] == "\\" else 1
        if end >= len(self.text):
            reason = "it has an unfinished backtick substitution"
            raise ShellWordError(reason)
        raw = self.text[start:end]
        body = _BACKTICK_ESCAPES.sub(r"\1", raw)
        nested = _ShellReader(body, self.depth + 1)
        if self.expansion_start or self.quote_span or self.document_span:
            removed = {m.start() for m in _BACKTICK_ESCAPES.finditer(raw)}
            offsets = [start + index for index in range(len(raw)) if index not in removed]
            if visit := self.expansion_start:
                nested.expansion_start = lambda index: visit(offsets[index])
            if quoted := self.quote_span:
                nested.quote_span = lambda span: quoted((offsets[span[0]], offsets[span[1] - 1] + 1))
            if document := self.document_span:
                nested.document_span = lambda span: document((offsets[span[0]], offsets[span[1] - 1] + 1, span[2]))
        nested.scan()
        nested._capture_documents()
        return body, end

    def _capture_documents(self) -> None:
        if document := self.document_span:
            for span in self.result.document_spans():
                document(span)

    def _arithmetic_end(self, pos: int) -> int:
        nested = _ShellReader(
            self.text,
            self.depth + 1,
            expansion_start=self.expansion_start,
            quote_span=self.quote_span,
            document_span=self.document_span,
        )
        reader = WordReader(
            lambda index: self.text[index] in "()",
            nested.read_substitution,
            parameter_start=self.expansion_start,
            quote_span=self.quote_span,
        )
        parens = 0
        while pos < len(self.text):
            if self.text[pos] == "(":
                parens += 1
                pos += 1
            elif self.text[pos] == ")":
                if not parens:
                    if self.text.startswith("))", pos):
                        self.bodies.extend(nested.bodies)
                        return pos + 2
                    break
                parens -= 1
                pos += 1
            else:
                pos = reader.read(self.text, pos).end
        reason = "it has an unfinished arithmetic substitution"
        raise ShellWordError(reason)

    def _newline(self) -> None:
        self._require_delimiter()
        start = self.pos
        self.pos += 2 if self.text.startswith("\r\n", start) else 1
        raw = self.text[start : self.pos]
        if self.pending:
            opener = self.text[self.text.rfind("\n", 0, start) + 1 : self.pos]
            for index, strip_tabs in self.pending:
                token = self.result.tokens[index]
                closing, end = _read_heredoc(
                    self.text, self.pos, token.value, strip_tabs=strip_tabs, quoted=token.quoted
                )
                body = self.text[self.pos : closing]
                self.result.documents[index] = HeredocBody(
                    body,
                    opener,
                    token.quoted,
                    terminated=True,
                    end=end,
                    start=self.pos,
                    terminator=closing,
                    substitutions=tuple(self._body_substitutions(body)) if not token.quoted else (),
                )
                self.result.body_substitutions.extend(self.result.documents[index].substitutions)
                self.pos = end
            self.pending.clear()
        self.result.tokens.append(Token("\n", TokenKind.OP, raw, start))

    def _body_substitutions(self, text: str) -> list[str]:
        reader = _ShellReader(text, self.depth)
        if visit := self.expansion_start:
            offset = self.pos
            reader.expansion_start = lambda index: visit(offset + index)
        pos = 0
        parameter = WordReader(
            lambda index: index != pos, reader.read_substitution, parameter_start=reader.expansion_start
        )
        while pos < len(text):
            if text[pos] == "\\":
                pos += 2
            elif text.startswith("${", pos):
                pos = parameter.read(text, pos).end
            elif text[pos] == "`" or text.startswith("$(", pos):
                pos = reader.read_substitution(pos)
            else:
                pos += 1
        return reader.bodies


def read_shell(
    command: str,
    *,
    preserve_substitution: bool = True,
    capture_quotes: bool = False,
    detached_documents: bool = False,
) -> ShellInput:
    """Read shell input with optional support for detached document heads in bounded fragments."""
    reader = _ShellReader(command, preserve_substitution=preserve_substitution)
    if capture_quotes:
        reader.quote_span = reader.result.quoted_spans.append
        reader.document_span = reader.result.nested_document_spans.append
    try:
        reader.scan(detached_documents=detached_documents)
    except ShellWordError as exc:
        end = reader.pos
        if reader.pending:
            end = reader.result.tokens[reader.pending[0][0] - 1].start
        elif reader.delimiter_for:
            end = reader.result.tokens[-1].start
        exc.complete_prefix = command[:end]
        raise
    return reader.result


def unreadable_reason(command: str) -> str:
    try:
        read_shell(command)
    except ShellWordError as exc:
        return exc.refusal
    return ""


def tokenize(
    command: str, *, heredoc_bodies: list[HeredocBody] | None = None, punctuation: bool = False
) -> list[Token]:
    shell = read_shell(command)
    if heredoc_bodies is not None:
        heredoc_bodies.extend(shell.documents.values())
    if punctuation:
        return shell.tokens
    return shell.hook_tokens()


def split_words(
    text: str, *, comments: bool = False, punctuation: bool | str = False, whitespace: str = " \t\r\n"
) -> list[str]:
    operators = OPERATOR_CHARS if punctuation is True else set(punctuation or "")
    breaks = set(whitespace) | set(operators)
    if comments:
        breaks.add("#")
    reader = WordReader(lambda pos: text[pos] in breaks, argument_list=True)
    words = []
    pos = 0
    while pos < len(text):
        char = text[pos]
        if char in whitespace:
            pos += 1
        elif comments and char == "#":
            pos = _comment_end(text, pos)
        elif char in operators:
            end = pos + 1
            while end < len(text) and text[end] in operators:
                end += 1
            words.append(text[pos:end])
            pos = end
        else:
            word = reader.read(text, pos)
            words.append(word.value)
            pos = word.end
    return words


def without_comments(command: str, *, newline: str = "\n") -> str:
    """Remove shell comments and replace logical line breaks, preserving quoted text."""
    shell = read_shell(command)
    edits = [(start, end, "") for start, end in shell.comments]
    edits.extend(
        (token.start, token.start + len(token.raw), newline)
        for token in shell.tokens
        if token.kind is TokenKind.OP and token.value == "\n"
    )
    return shell.replace_spans(command, edits)


def shell_tokens(command: str) -> list[str] | None:
    """*command*'s words and operators, quotes removed and newlines read as ``;``; ``None`` when it cannot be split."""
    try:
        return [
            ";" if token.kind is TokenKind.OP and token.value == "\n" else token.value
            for token in read_shell(command).tokens
        ]
    except ShellWordError:
        return None
