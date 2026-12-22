"""Split a captured page body into the units the diff compares.

One parser for both renderers a capture can come from: the interactive
connector's HTML-ish output (``<tr>``/``<td>`` rows, ``<callout>``) and the
headless API renderer's Markdown (``| a | b |`` rows, ``> `` quotes). The kinds
are the same either way; only the surface syntax differs.
"""

import re
from dataclasses import dataclass
from typing import Literal

type BlockKind = Literal["heading", "para", "bullet", "row", "code", "callout"]

_SPAN = re.compile(r"<span(?P<attrs>[^>]*)>|</span>")
_WHITESPACE = re.compile(r"\s+")
_STRUCTURAL = re.compile(r"^\s*(?:</?table\b[^>]*>|</?tbody>|</?thead>|<empty-block\s*/?>)\s*$")
_TABLE_SEPARATOR = re.compile(r"^\|[\s|:-]+\|$")
_LIST_MARKER = re.compile(r"^(?:[-*+]\s|\d+[.)]\s)")
_CELL_TAGS = re.compile(r"^<t[dh]>|</t[dh]>$")

#: Below this heading level a heading names a subsection rather than a section.
_SECTION_LEVEL = 2


def strip_discussion_spans(text: str) -> str:
    """Drop ``<span discussion-urls=...>`` wrappers, keeping the text they wrap.

    The wrapper carries the discussion id, so a heading someone commented on
    otherwise reads as changed on every diff. Only the wrapper's own closing tag
    is dropped, so an unrelated ``<span>`` in the body survives intact.
    """
    out: list[str] = []
    end = 0
    open_spans: list[bool] = []
    for match in _SPAN.finditer(text):
        out.append(text[end : match.start()])
        end = match.end()
        if match.group(0).startswith("</"):
            was_wrapper = open_spans.pop() if open_spans else False
            if not was_wrapper:
                out.append(match.group(0))
            continue
        is_wrapper = "discussion-urls=" in (match.group("attrs") or "")
        open_spans.append(is_wrapper)
        if not is_wrapper:
            out.append(match.group(0))
    out.append(text[end:])
    return "".join(out)


@dataclass(slots=True)
class Block:
    """One diffable unit, labelled with the headings it sits under."""

    kind: BlockKind
    text: str
    level: int = 0
    section: str = ""
    heading: str = ""

    @property
    def key(self) -> str:
        return _WHITESPACE.sub(" ", self.text).strip()


class _BodyParser:
    """Walks the body's lines once, emitting one block per construct."""

    def __init__(self, body: str) -> None:
        self._lines = strip_discussion_spans(body).split("\n")
        self._at = 0

    def parse(self) -> list[Block]:
        blocks: list[Block] = []
        while self._at < len(self._lines):
            block = self._next_block()
            if block is not None:
                blocks.append(block)
        return _label_with_headings(blocks)

    def _next_block(self) -> Block | None:
        raw = self._lines[self._at]
        line = raw.strip()
        if not line or _STRUCTURAL.match(raw) or _TABLE_SEPARATOR.match(line):
            self._at += 1
            return None
        if line.startswith("```"):
            return self._fenced_code()
        if line.startswith("<tr>"):
            return self._html_row()
        if line.startswith("#"):
            self._at += 1
            return Block(kind="heading", text=line, level=len(line) - len(line.lstrip("#")))
        self._at += 1
        return Block(kind=self._plain_kind(line), text=line)

    @staticmethod
    def _plain_kind(line: str) -> BlockKind:
        if line.startswith("|"):
            return "row"
        if line.startswith(("<callout", "</callout", ">")):
            return "callout"
        return "bullet" if _LIST_MARKER.match(line) else "para"

    def _fenced_code(self) -> Block:
        collected = [self._lines[self._at]]
        self._at += 1
        while self._at < len(self._lines):
            collected.append(self._lines[self._at])
            closed = self._lines[self._at].strip().startswith("```")
            self._at += 1
            if closed:
                break
        return Block(kind="code", text="\n".join(collected))

    def _html_row(self) -> Block:
        cells: list[str] = []
        self._at += 1
        while self._at < len(self._lines) and not self._lines[self._at].strip().startswith("</tr>"):
            cells.append(_CELL_TAGS.sub("", self._lines[self._at].strip()))
            self._at += 1
        self._at += 1
        return Block(kind="row", text=" | ".join(cells))


def _label_with_headings(blocks: list[Block]) -> list[Block]:
    """Attach each block's nearest section and nearest preceding heading."""
    section = ""
    heading = ""
    for block in blocks:
        if block.kind != "heading":
            block.section = section
            block.heading = heading
            continue
        title = block.text.lstrip("#").strip()
        if block.level <= _SECTION_LEVEL:
            section, heading = title, ""
        else:
            heading = title
        block.section = section
    return blocks


def parse_blocks(body: str) -> list[Block]:
    return _BodyParser(body).parse()
