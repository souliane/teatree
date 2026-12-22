import re
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import override

_FENCE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})")
_HTML = re.compile(r"<(pre|code|script|style|blockquote|q)(?=[ \t\r\n/>])", re.IGNORECASE)
_EXAMPLE = re.compile(r"\b(?:closed\s+grammar|for\s+example|e\.g\.|such\s+as)\s*\(", re.IGNORECASE)
_QUOTES = {'"': '"', "'": "'", "“": "”", "\u2018": "\u2019"}
_MARKER = "[non-authority]"


class _HtmlLiteral(HTMLParser):
    def __init__(self, tag: str) -> None:
        super().__init__(convert_charrefs=False)
        self.tag = tag.lower()
        self.depth = 0
        self.closed = False

    @override
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == self.tag:
            self.depth += 1

    @override
    def handle_endtag(self, tag: str) -> None:
        if tag == self.tag:
            self.depth -= 1
            if self.depth == 0:
                self.closed = True


@dataclass(frozen=True, slots=True)
class LiteralSource:
    text: str

    def mask(self) -> str:
        output: list[str] = []
        index = 0
        while index < len(self.text):
            if (end := self._literal_end(index)) is None:
                output.append(self.text[index])
                index += 1
            else:
                output.extend(
                    _MARKER + ("\n" if line.endswith("\n") else "")
                    for line in self.text[index:end].splitlines(keepends=True)
                )
                index = end
        return "".join(output)

    def _literal_end(self, index: int) -> int | None:
        if (index == 0 or self.text[index - 1] == "\n") and (end := self._line_literal_end(index)) is not None:
            return end
        if (end := self._atomic_end(index)) is not None:
            return end
        if match := _EXAMPLE.match(self.text, index):
            return self._example_end(match.end() - 1)
        return None

    def _line_literal_end(self, index: int) -> int | None:
        newline = self.text.find("\n", index)
        end = len(self.text) if newline < 0 else newline + 1
        line = self.text[index:end]
        if line.startswith(("    ", "\t")):
            return end
        if match := _FENCE.match(line):
            marker = match[1]
            closing = re.compile(r"(?m)^[ ]{0,3}" + re.escape(marker[0]) + "{" + str(len(marker)) + r",}[ \t]*(?:\n|$)")
            found = closing.search(self.text, end)
            return found.end() if found is not None else len(self.text)
        return None

    def _atomic_end(self, index: int) -> int | None:
        if self.text.startswith("<!--", index):
            closing = self.text.find("-->", index + 4)
            return len(self.text) if closing < 0 else closing + 3
        if self.text[index] == "<" and (html := _HTML.match(self.text, index)) is not None:
            return self._html_end(index, html[1])
        if self.text[index] == "`":
            return self._code_end(index)
        char = self.text[index]
        if char in _QUOTES and not (char == "'" and index > 0 and self.text[index - 1].isalnum()):
            return self._quoted_end(index, _QUOTES[char])
        return None

    def _html_end(self, index: int, tag: str) -> int:
        parser = _HtmlLiteral(tag)
        cursor = index
        while cursor < len(self.text):
            closing = self.text.find(">", cursor)
            end = len(self.text) if closing < 0 else closing + 1
            parser.feed(self.text[cursor:end])
            cursor = end
            if parser.closed:
                return cursor
        return len(self.text)

    def _code_end(self, index: int) -> int:
        end = index + 1
        while end < len(self.text) and self.text[end] == "`":
            end += 1
        closing = re.compile(r"(?<!`)`{" + str(end - index) + r"}(?!`)")
        found = closing.search(self.text, end)
        return len(self.text) if found is None else found.end()

    def _quoted_end(self, index: int, closing: str) -> int:
        cursor = index + 1
        while cursor < len(self.text):
            if self.text[cursor] == closing and not self._escaped(cursor):
                within_word = (
                    closing in {"'", "\u2019"}
                    and self.text[cursor - 1].isalnum()
                    and cursor + 1 < len(self.text)
                    and self.text[cursor + 1].isalnum()
                )
                if not within_word:
                    return cursor + 1
            cursor += 1
        return len(self.text)

    def _escaped(self, index: int) -> bool:
        slashes = 0
        while index > 0 and self.text[index - 1] == "\\":
            slashes += 1
            index -= 1
        return bool(slashes % 2)

    def _example_end(self, opening: int) -> int:
        depth = 1
        cursor = opening + 1
        while cursor < len(self.text):
            if (end := self._atomic_end(cursor)) is not None:
                cursor = end
                continue
            if self.text[cursor] == "(":
                depth += 1
            elif self.text[cursor] == ")":
                depth -= 1
                if depth == 0:
                    return cursor + 1
            cursor += 1
        return len(self.text)
