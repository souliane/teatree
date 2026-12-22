"""Decode one shell word up to its caller's boundary."""

from collections.abc import Callable
from dataclasses import dataclass

from teatree.hooks._shell_ansi_c import decode_ansi_c

_DOUBLE_QUOTE_ESCAPES = frozenset({'"', "\\", "`", "$", "\n"})


class ShellWordError(ValueError):
    complete_prefix = ""

    @property
    def refusal(self) -> str:
        return f"Unreadable shell command: {self}"


@dataclass(frozen=True, slots=True)
class ShellWord:
    value: str
    end: int
    quoted: bool
    expands: bool


@dataclass(frozen=True, slots=True)
class WordReader:
    boundary: Callable[[int], bool]
    substitution: Callable[[int], int] | None = None
    check: Callable[[int, str], None] | None = None
    preserve_substitution: bool = False
    argument_list: bool = False
    parameter_start: Callable[[int], None] | None = None
    quote_span: Callable[[tuple[int, int]], None] | None = None

    def read(self, text: str, start: int) -> ShellWord:
        parts: list[str] = []
        quote = ""
        parameters: list[str] = []
        quote_starts: list[int] = []
        quoted = expands = False
        pos = start
        while pos < len(text) and (parameters or quote or not self.boundary(pos)):
            char = text[pos]
            if self.check:
                self.check(pos, quote)
            if char in {"'", '"'} and quote in {"", char}:
                self._track_quote(quote_starts, quote, pos)
                quote = "" if quote else char
                quoted = True
                pos += 1
            elif self.substitution and quote != "'" and text.startswith("${", pos):
                self._open_parameter(parameters, quote, pos)
                parts.append("${")
                quote = ""
                expands = True
                pos += 2
            elif parameters and not quote and char == "}":
                quote = parameters.pop()
                parts.append(char)
                pos += 1
            elif not self.argument_list and not quote and text.startswith("$'", pos):
                value, pos = self._ansi_piece(text, pos, capture=not quote_starts)
                parts.append(value)
                quoted = True
            elif not quote and self.substitution and text.startswith('$"', pos):
                pos += 1
            elif self.substitution and quote != "'" and self._substitutes(text, pos, quote):
                end = self.substitution(pos)
                parts.append(text[pos:end] if self.preserve_substitution else "$(...)")
                pos = end
                expands = True
            elif char == "\\" and quote != "'" and (not quote or text[pos + 1 : pos + 2] in self._double_escapes()):
                value, pos = self._escape(text, pos)
                parts.append(value)
                quoted |= not quote and bool(value)
            else:
                expands |= char == "$" and quote != "'"
                parts.append(char)
                pos += 1
        self._closed(parameters, quote)
        return ShellWord("".join(parts), pos, quoted, expands)

    def _track_quote(self, starts: list[int], quote: str, pos: int) -> None:
        if self.quote_span is None:
            return
        if not quote:
            starts.append(pos)
            return
        start = starts.pop()
        if not starts:
            self.quote_span((start, pos + 1))

    def _open_parameter(self, parameters: list[str], quote: str, pos: int) -> None:
        parameters.append(quote)
        if self.parameter_start:
            self.parameter_start(pos)

    def _closed(self, parameters: list[str], quote: str) -> None:
        if parameters:
            reason = "it has an unfinished parameter substitution"
            raise ShellWordError(reason)
        self._closing_quote(closed=not quote)

    def _double_escapes(self) -> frozenset[str]:
        return frozenset({'"', "\\"}) if self.argument_list else _DOUBLE_QUOTE_ESCAPES

    def _escape(self, text: str, pos: int) -> tuple[str, int]:
        if pos + 1 == len(text):
            reason = "it has an unfinished escape"
            raise ShellWordError(reason)
        if self.argument_list:
            return text[pos + 1], pos + 2
        if text.startswith("\\\r\n", pos):
            return "", pos + 3
        following = text[pos + 1]
        return ("" if following == "\n" else following), pos + 2

    def _ansi_piece(self, text: str, pos: int, *, capture: bool) -> tuple[str, int]:
        end = pos + 2
        while end < len(text) and text[end] != "'":
            end += 2 if text[end] == "\\" else 1
        self._closing_quote(closed=end < len(text))
        if self.quote_span and capture:
            self.quote_span((pos, end + 1))
        try:
            return decode_ansi_c(text[pos + 2 : end]), end + 1
        except ValueError as exc:
            raise ShellWordError(str(exc)) from exc

    @staticmethod
    def _closing_quote(*, closed: bool) -> None:
        if not closed:
            reason = "it has an unterminated quote"
            raise ShellWordError(reason)

    @staticmethod
    def _substitutes(text: str, pos: int, quote: str) -> bool:
        return text[pos] == "`" or text.startswith("$(", pos) or (not quote and text.startswith(("<(", ">("), pos))
