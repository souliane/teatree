"""Parsed shell tokens and projections of command and document boundaries."""

from collections.abc import Iterator
from dataclasses import dataclass, field
from enum import Enum
from itertools import chain, starmap
from typing import Final

type _Pipeline = tuple[tuple[str, ...], ...]


class TokenKind(Enum):
    """Whether a token is a regular word or a shell metacharacter."""

    WORD = "word"
    OP = "op"


@dataclass(frozen=True)
class Token:
    """One decoded shell token.

    ``value`` is the shell-decoded text (quotes removed, escapes applied);
    ``raw`` is the verbatim source span the token was lexed from (quotes
    and escapes intact). ``raw`` lets a consumer apply shell rules that
    depend on quoting — e.g. recognising a leading ``NAME=val`` env
    assignment only when the name and ``=`` are UNQUOTED (``'A'=1`` is a
    command literal, not an assignment). ``raw`` defaults to ``""`` so
    existing in-process constructions stay valid.
    """

    value: str
    kind: TokenKind
    raw: str = ""
    start: int = field(default=0, compare=False)
    quoted: bool = field(default=False, compare=False)
    expands: bool = field(default=False, compare=False)
    substitutions: tuple[str, ...] = field(default=(), compare=False)

    @property
    def output_substitution(self) -> bool:
        return self.raw.startswith(">(")


@dataclass(frozen=True)
class HeredocBody:
    body: str
    opener_line: str
    quoted: bool
    terminated: bool
    end: int
    start: int = 0
    terminator: int = 0
    substitutions: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Redirection:
    operator: Token
    operand: Token | None

    @property
    def file_output(self) -> bool:
        return self.operator.value in {">", ">>", ">|", "&>", "&>>"}


@dataclass(frozen=True, slots=True)
class CommandSegment:
    start: int
    words: tuple[Token, ...]
    redirects: tuple[Redirection, ...]
    separator: str

    @property
    def argv(self) -> tuple[str, ...]:
        return tuple(word.value for word in self.words)

    @property
    def pipes_stdout(self) -> bool:
        return self.separator in _PIPES

    def here_string_operands(self) -> Iterator[Token | None]:
        return (redirect.operand for redirect in self.redirects if redirect.operator.value == "<<<")


@dataclass(frozen=True, slots=True)
class DocumentCommand:
    segment_start: int
    head: int
    head_end: int
    body: HeredocBody
    target: str
    consumer: tuple[str, ...]
    piped_to: _Pipeline
    delimiter: Token
    output_substitution: bool
    compound_consumers: _Pipeline

    @property
    def reachable_commands(self) -> _Pipeline:
        return (self.consumer, *self.compound_consumers, *self.piped_to)


@dataclass
class ShellInput:
    tokens: list[Token] = field(default_factory=list)
    documents: dict[int, HeredocBody] = field(default_factory=dict)
    comments: list[tuple[int, int]] = field(default_factory=list)
    body_substitutions: list[str] = field(default_factory=list)
    quoted_spans: list[tuple[int, int]] = field(default_factory=list)
    nested_document_spans: list[tuple[int, int, str]] = field(default_factory=list)

    @property
    def substitutions(self) -> list[str]:
        return [*(body for token in self.tokens for body in token.substitutions), *self.body_substitutions]

    def hook_tokens(self, *, omit_documents: bool = False) -> list[Token]:
        tokens: list[Token] = []
        end = -1
        omitted = {part for index in self.documents for part in (index - 1, index)} if omit_documents else set()
        for index, part in enumerate(self.tokens):
            if index in omitted:
                end = -1
                continue
            token = part
            raw = token.raw
            if token.kind is TokenKind.OP:
                if token.value in {";;", ";&", ";;&", "|&"}:
                    tokens.extend(Token(char, TokenKind.OP, char) for char in raw)
                    end = -1
                    continue
                if token.value == ")" or not is_command_separator(token):
                    token = Token(token.value, TokenKind.WORD, raw, token.start)
            if tokens and token.start == end and token.kind is tokens[-1].kind is TokenKind.WORD:
                last = tokens.pop()
                token = Token(
                    last.value + token.value,
                    TokenKind.WORD,
                    last.raw + raw,
                    last.start,
                    quoted=last.quoted or token.quoted,
                    expands=last.expands or token.expands,
                    substitutions=last.substitutions + token.substitutions,
                )
            tokens.append(token)
            end = token.start + len(token.raw)
        return tokens

    def document_heads(self) -> list[tuple[int, int, str]]:
        return [
            (self.tokens[index - 1].start, self.tokens[index].start + len(self.tokens[index].raw), " ")
            for index in self.documents
        ]

    def document_spans(self) -> list[tuple[int, int, str]]:
        return [*self.document_heads(), *((body.start, body.end, "") for body in self.documents.values())]

    def command_segments(self) -> list[CommandSegment]:
        return list(starmap(_read_segment, _command_segments(self.tokens)))

    def command_skeleton(self, text: str) -> str:
        spans = [
            *self.document_spans(),
            *self.nested_document_spans,
            *((start, end, " ") for start, end in self.quoted_spans),
        ]
        outer: list[tuple[int, int, str]] = []
        for span in sorted(spans, key=lambda span: (span[0], -span[1])):
            if not outer or span[0] >= outer[-1][1]:
                outer.append(span)
        return self.replace_spans(text, outer)

    def document_commands(self) -> list[DocumentCommand]:
        if not self.documents:
            return []
        by_start = {self.tokens[index - 1].start: index for index in self.documents}
        commands: list[DocumentCommand] = []
        segments = list(starmap(_read_segment, _command_segments(self.tokens, keep_boundaries=True)))
        groups = _compound_groups(segments)
        for position, downstream in _pipeline_members(segments, groups):
            segment = segments[position]
            indexes = [
                by_start[entry.operator.start] for entry in segment.redirects if entry.operator.start in by_start
            ]
            if not indexes:
                continue
            target = next(
                (entry.operand.value for entry in segment.redirects if entry.file_output and entry.operand), ""
            )
            output_substitution = any(
                token.output_substitution
                for token in (*segment.words, *(entry.operand for entry in segment.redirects if entry.operand))
            )
            compound_consumers = _compound_consumers(position, segments, groups)
            for index in indexes:
                delimiter = self.tokens[index]
                commands.append(
                    DocumentCommand(
                        segment.start,
                        self.tokens[index - 1].start,
                        delimiter.start + len(delimiter.raw),
                        self.documents[index],
                        target,
                        segment.argv,
                        downstream,
                        delimiter,
                        output_substitution,
                        compound_consumers,
                    )
                )
        return sorted(commands, key=lambda command: command.head)

    @staticmethod
    def replace_spans(text: str, spans: list[tuple[int, int, str]]) -> str:
        pieces: list[str] = []
        end = 0
        for start, stop, value in sorted(spans):
            pieces.extend((text[end:start], value))
            end = stop
        return "".join((*pieces, text[end:]))


# Operator values that delimit one logical command from the next. A bare ``(``
# (emitted only at a command boundary — never the ``$(`` / ``<(`` / ``>(`` glue)
# opens a subshell whose body is a fresh command list, so it delimits too.
_COMMAND_SEPARATORS: Final[frozenset[str]] = frozenset(
    {";", "|", "&", "&&", "||", "\n", "(", ")", "|&", ";;", ";&", ";;&"}
)
_PIPES = frozenset({"|", "|&"})
_GROUP_END = {"(": ")", "{": "}", "if": "fi", "case": "esac"} | dict.fromkeys(
    ("for", "select", "while", "until"), "done"
)
_GROUP_END_WORDS = frozenset(_GROUP_END.values()) - {")"}
_GROUP_PREFIXES = frozenset(_GROUP_END) | _GROUP_END_WORDS | {"then", "else", "elif", "do", "!", "time"}


def is_command_separator(token: Token) -> bool:
    """Return True iff ``token`` ends the current command segment."""
    return token.kind is TokenKind.OP and token.value in _COMMAND_SEPARATORS


def split_commands(tokens: list[Token]) -> list[list[Token]]:
    """Group a token stream into nonempty command segments."""
    return [segment for segment, _separator in _command_segments(tokens)]


def _command_segments(tokens: list[Token], *, keep_boundaries: bool = False) -> Iterator[tuple[list[Token], str]]:
    current: list[Token] = []
    after_pipe = False
    for tok in tokens:
        if is_command_separator(tok):
            if not current and after_pipe and tok.value == "\n":
                continue
            if current or keep_boundaries:
                yield current, tok.value
                current = []
            after_pipe = tok.value in _PIPES
        else:
            current.append(tok)
    if current:
        yield current, ""


def _read_segment(segment: list[Token], separator: str) -> CommandSegment:
    words: list[Token] = []
    redirects: list[Redirection] = []
    index = 0
    while index < len(segment):
        token = segment[index]
        following = segment[index + 1] if index + 1 < len(segment) else None
        index += 1
        if token.kind is TokenKind.OP:
            operand = following if following and following.kind is TokenKind.WORD else None
            redirects.append(Redirection(token, operand))
            index += int(operand is not None)
        elif not (
            token.raw.isdigit()
            and following
            and following.kind is TokenKind.OP
            and token.start + len(token.raw) == following.start
        ):
            words.append(token)
    return CommandSegment(segment[0].start if segment else 0, tuple(words), tuple(redirects), separator)


def _group_markers(segment: CommandSegment) -> Iterator[str]:
    for word in segment.words:
        if word.raw not in _GROUP_PREFIXES:
            break
        yield word.raw
        if word.raw in {"case", "for", "select"}:
            break
    yield segment.separator


def _compound_groups(segments: list[CommandSegment]) -> dict[int, list[int]]:
    pending: list[tuple[str, int]] = []
    groups: dict[int, list[int]] = {}
    for position, segment in enumerate(segments):
        for marker in _group_markers(segment):
            if end := _GROUP_END.get(marker):
                pending.append((end, position))
            elif pending and marker == pending[-1][0]:
                _, opening = pending.pop()
                groups.setdefault(position, []).append(opening)
    return groups


def _pipeline_members(segments: list[CommandSegment], groups: dict[int, list[int]]) -> Iterator[tuple[int, _Pipeline]]:
    following: _Pipeline = ()
    enclosing: dict[int, _Pipeline] = {}
    closing_by_opening = {opening: close for close, openings in groups.items() for opening in openings}
    for position in range(len(segments) - 1, -1, -1):
        segment = segments[position]
        direct = following if segment.pipes_stdout or segment.separator == "(" else ()
        if openings := groups.get(position):
            suffix = segments[position + 1 : position + 2]
            group_pipes = segment.pipes_stdout or bool(
                segment.separator == ")" and suffix and not suffix[0].words and suffix[0].pipes_stdout
            )
            for opening in openings:
                enclosing[opening] = (*enclosing.get(opening, ()), *(following if group_pipes else ()))
            direct = ()
        yield position, (*direct, *chain.from_iterable(enclosing.values()))
        outer_pipeline = enclosing.pop(position, ())
        if (close := closing_by_opening.get(position)) is not None and position and segments[position - 1].pipes_stdout:
            following = (*_group_commands(segments, position, close), *outer_pipeline)
        else:
            argv = (segment.argv,) if segment.words and segment.words[0].raw not in _GROUP_END_WORDS else ()
            following = (*argv, *direct, *outer_pipeline)


def _compound_consumers(position: int, segments: list[CommandSegment], groups: dict[int, list[int]]) -> _Pipeline:
    segment = segments[position]
    close = position
    if not segment.words and position and segments[position - 1].separator == ")":
        close -= 1
    elif not segment.words or segment.words[0].raw not in _GROUP_END_WORDS:
        return ()
    if openings := groups.get(close):
        return _group_commands(segments, min(openings), close)
    return ()


def _group_commands(segments: list[CommandSegment], opening: int, close: int) -> _Pipeline:
    return tuple(
        stage.argv
        for stage in segments[opening : close + 1]
        if stage.words and stage.words[0].raw not in _GROUP_END_WORDS
    )
