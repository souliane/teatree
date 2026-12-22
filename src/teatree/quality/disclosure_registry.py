"""The disclosure registry: phrases a PR title or body must not carry, each with samples that prove it can still match.

A PR that says it is unverified or incomplete should not merge, so the merge gate reads the phrases from one data file.
The guard-rail ratchet reads the same file, and a pattern that no longer matches its own recorded samples (``a^``, a
typo, a narrowing) is a dead pattern the ratchet reports as weaker. A row carries ``samples`` that must fire,
``non_samples`` that must not, and ``names``: the short labels the gate's own documentation uses for what the row
catches.

Markdown markup is noise to the match, not a hiding place. The text is scanned with backticks, quote markers, fence
lines and emphasis stripped, so a code span around the count in "8/9 criteria pass" changes nothing. A stretch of quoted
text is read as a mention, and not as an admission, only when it is an inline code span that stands alone in a list
item, a table cell or a line and is exactly one of the row's documented names. The same words in a sentence, a
blockquote, a fence or bare text are an admission, so wrapping a claim in backticks does not hide it. The scan is
linear in the size of the text and runs once per text, however many rows read it, so adversarial markup cannot stall
the merge chokepoint.
"""

import re
from bisect import bisect_right
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Final

_FLAGS: Final = re.IGNORECASE | re.MULTILINE
_FENCE_LINE: Final = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})(.*)$")
_QUOTE_LINE: Final = re.compile(r"^[ \t]{0,3}(?:>[ \t]?)+(.*)$")
_BULLET: Final = re.compile(r"^([ \t]*[-*+][ \t]+)(.*)$")
_BACKTICKS: Final = re.compile(r"`+")
_EXCERPT_CHARS: Final = 80
_LEAD_MARKER: Final = re.compile(r"[ \t]*(?:[-*+][ \t]+|\d{1,3}[.)][ \t]+|\|[ \t]*)?")
_TRAIL_MARKER: Final = re.compile(r"[ \t]*[:;,.]?[ \t]*(?:\||(?=\n)|\Z)")
_MAX_LEAD: Final = 16

type Region = tuple[int, int]


@dataclass(frozen=True, slots=True)
class DisclosureRow:
    id: str
    pattern: str
    shortfall: bool = False
    samples: tuple[str, ...] = ()
    non_samples: tuple[str, ...] = ()
    names: tuple[str, ...] = ()

    def regex(self) -> re.Pattern[str]:
        return re.compile(self.pattern, _FLAGS)

    def excerpts(self, text: str) -> list[str]:
        """Each stretch of *text* this row fires on, markup stripped (a ``shortfall`` row only when N < M)."""
        return self.excerpts_in(*scan_markup(text))

    def excerpts_in(self, clean: str, regions: list[Region]) -> list[str]:
        """:meth:`excerpts` on a text :func:`scan_markup` already stripped, so many rows share one scan."""
        names = {_normal(name) for name in self.names}
        found: list[str] = []
        for match in self.regex().finditer(clean):
            if self.shortfall and int(match.group(1)) >= int(match.group(2)):
                continue
            if _is_documented_name(clean, regions, match.span(), names):
                continue
            found.append(" ".join(match.group(0).split())[:_EXCERPT_CHARS])
        return found

    def is_alive(self) -> bool:
        """True when the pattern compiles and fires on every recorded sample, and at least one is recorded."""
        try:
            return bool(self.samples) and all(self.excerpts(sample) for sample in self.samples)
        except re.error:
            return False


def _normal(text: str) -> str:
    return " ".join(text.casefold().split())


def _is_documented_name(clean: str, regions: list[Region], span: Region, names: set[str]) -> bool:
    """Whether the match sits inside one quoted stretch whose whole text is a documented name."""
    index = bisect_right(regions, (span[0], len(clean) + 1)) - 1
    if index < 0:
        return False
    start, end = regions[index]
    return start <= span[0] and span[1] <= end and _normal(clean[start:end]) in names


def scan_markup(text: str) -> tuple[str, list[Region]]:
    """*text* with markdown markup stripped, and the ``(start, end)`` of each quoted stretch within the result."""
    lines = text.replace("\r\n", "\n").split("\n")
    fenced = _fenced_lines(lines)
    out: list[str] = []
    regions: list[Region] = []
    length = 0
    paragraph: list[str] = []

    def emit(piece: str) -> None:
        nonlocal length
        out.append(piece)
        length += len(piece)

    def flush() -> None:
        if paragraph:
            _emit_paragraph(paragraph, emit, regions, lambda: length)
            paragraph.clear()

    for index, line in enumerate(lines):
        if index in fenced:
            flush()
            emit(fenced[index] or "")
            emit("\n")
        elif quoted := _QUOTE_LINE.match(line):
            flush()
            emit(quoted.group(1).strip())
            emit("\n")
        elif not line.strip():
            flush()
            emit("\n")
        else:
            paragraph.append(line)
    flush()
    regions.sort()
    return "".join(out), regions


def _fenced_lines(lines: list[str]) -> dict[int, str | None]:
    """Line index -> its content (``None`` for a fence marker) for every line of a CLOSED fenced block."""
    fenced: dict[int, str | None] = {}
    failed: dict[str, int] = {}
    index = 0
    while index < len(lines):
        opener = _FENCE_LINE.match(lines[index])
        if opener is None:
            index += 1
            continue
        marker = opener.group(1)
        closer = None if failed.get(marker[0], 1 << 30) <= len(marker) else _closing_fence(lines, index, marker)
        if closer is None:
            failed[marker[0]] = min(failed.get(marker[0], 1 << 30), len(marker))
            index += 1
            continue
        fenced[index] = fenced[closer] = None
        fenced.update({inner: lines[inner].strip() for inner in range(index + 1, closer)})
        index = closer + 1
    return fenced


def _closing_fence(lines: list[str], opener: int, marker: str) -> int | None:
    for index in range(opener + 1, len(lines)):
        found = _FENCE_LINE.match(lines[index])
        if (
            found
            and found.group(1)[0] == marker[0]
            and len(found.group(1)) >= len(marker)
            and not found.group(2).strip()
        ):
            return index
    return None


def _emit_paragraph(
    lines: list[str], emit: Callable[[str], None], regions: list[Region], here: Callable[[], int]
) -> None:
    """Emit one paragraph with code spans unwrapped (each recorded as a quoted stretch) and emphasis stripped."""
    text = "\n".join(lines)
    runs = [(match.start(), match.end()) for match in _BACKTICKS.finditer(text)]
    breaks = [match.start() for match in re.finditer(r"\n", text)]
    by_length: dict[int, list[int]] = defaultdict(list)
    for position, (start, end) in enumerate(runs):
        by_length[end - start].append(position)
    cursor = 0
    position = 0
    while position < len(runs):
        start, end = runs[position]
        same = by_length[end - start]
        after = bisect_right(same, position)
        if after >= len(same):
            emit(_plain(text[cursor:start]))
            cursor = end
            position += 1
            continue
        close = same[after]
        emit(_plain(text[cursor:start]))
        inner_start = here()
        emit(text[end : runs[close][0]].strip().replace("\n", " "))
        if _stands_alone(text, breaks, start, runs[close][1]):
            regions.append((inner_start, here()))
        cursor = runs[close][1]
        position = close + 1
    emit(_plain(text[cursor:]))
    emit("\n")


def _stands_alone(text: str, breaks: list[int], start: int, stop: int) -> bool:
    """Whether the span ``text[start:stop]`` is the whole content of its list item, table cell or line."""
    before = bisect_right(breaks, start - 1)
    line_start = breaks[before - 1] + 1 if before else 0
    if start - line_start > _MAX_LEAD or _LEAD_MARKER.fullmatch(text, line_start, start) is None:
        return False
    return _TRAIL_MARKER.match(text, stop) is not None


def _plain(text: str) -> str:
    """Prose with emphasis markers removed; a leading list bullet stays, since a task-list box is matched on it."""
    kept: list[str] = []
    for line in text.split("\n"):
        bullet = _BULLET.match(line)
        kept.append(f"{bullet.group(1)}{bullet.group(2).replace('*', '')}" if bullet else line.replace("*", ""))
    return "\n".join(kept)


def parse_rows(document: object) -> list[DisclosureRow]:
    """The rows of a parsed ``merge_disclosures.yaml`` (anything malformed is skipped, never guessed)."""
    entries = document.get("disclosures", []) if isinstance(document, dict) else []
    return [
        DisclosureRow(
            id=str(entry["id"]),
            pattern=str(entry.get("pattern", "")),
            shortfall=bool(entry.get("shortfall")),
            samples=_strings(entry.get("samples")),
            non_samples=_strings(entry.get("non_samples")),
            names=_strings(entry.get("names")),
        )
        for entry in entries
        if isinstance(entry, dict) and "id" in entry
    ]


def _strings(value: object) -> tuple[str, ...]:
    return tuple(item for item in value if isinstance(item, str)) if isinstance(value, list) else ()


def disclosures_in(rows: Iterable[DisclosureRow], text: str) -> list[tuple[str, str]]:
    """Every ``(row id, excerpt)`` *text* discloses across *rows*."""
    clean, regions = scan_markup(text)
    return [(row.id, excerpt) for row in rows for excerpt in row.excerpts_in(clean, regions)]
