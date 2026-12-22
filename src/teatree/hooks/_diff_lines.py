"""Unified diff lines with their original positions and enclosing file paths."""

import re
from collections.abc import Iterator
from dataclasses import dataclass
from enum import Enum, auto

_HUNK = re.compile(r"^@{2,} (?P<parents>(?:-\d+(?:,\d+)? )+)\+(?P<start>\d+)(?:,(?P<count>\d+))? @+")


# A unified-diff ``+++ b/<path>`` new-file header. The ``b/`` prefix is optional
# and any trailing tab metadata (``\t<timestamp>``) is stripped, so ``path`` is
# the repo-relative file path.
_FILE_HEADER = re.compile(r"^\+\+\+ (?:b/)?(.+?)(?:\t.*)?$")

# File suffixes whose languages use ``//`` line comments and ``/* */`` blocks.
SLASH_COMMENT_SUFFIXES = (".ts", ".tsx", ".js", ".jsx", ".java", ".go", ".c", ".cpp", ".cs", ".scss", ".css")

# Docs / markdown files legitimately cite MRs / tickets and carry prose — both
# hooks exempt them (density additionally exempts config + tests; see its
# ``_is_exempt_file``).
DOC_SUFFIXES = (".md", ".rst", ".txt", ".adoc")
DOC_PATH_PREFIXES = ("docs/",)
DOC_BASENAME_PREFIXES = ("CHANGELOG",)


def is_added_line(raw: str) -> bool:
    """True for a unified-diff added body line (``+…`` but not the ``+++`` header)."""
    return raw.startswith("+") and not raw.startswith("+++")


def is_doc_path(path: str) -> bool:
    """True when ``path`` is markdown/docs (suffix, a ``docs/`` segment, or ``CHANGELOG*``)."""
    lowered = path.lower()
    if lowered.endswith(DOC_SUFFIXES):
        return True
    if any(lowered.startswith(prefix) or f"/{prefix}" in lowered for prefix in DOC_PATH_PREFIXES):
        return True
    basename = path.rsplit("/", 1)[-1]
    return any(basename.startswith(prefix) for prefix in DOC_BASENAME_PREFIXES)


class DiffKind(Enum):
    FILE = auto()
    HUNK = auto()
    ADDED = auto()
    REMOVED = auto()
    CONTEXT = auto()
    METADATA = auto()


@dataclass(frozen=True, slots=True)
class DiffLine:
    lineno: int
    raw: str
    kind: DiffKind
    path: str | None
    body: str
    target_start: int = 0


@dataclass(slots=True)
class _Hunk:
    parents: list[int]
    remaining: int

    @classmethod
    def from_header(cls, header: re.Match[str]) -> "_Hunk":
        return cls(
            [int(location.partition(",")[2] or "1") for location in header["parents"].split()],
            int(header["count"] or "1"),
        )

    def take(self, raw: str) -> tuple[DiffKind, str] | None:
        width = len(self.parents)
        prefix = raw[:width]
        if raw.startswith("\\ "):
            return DiffKind.METADATA, raw
        if not (self.remaining or any(self.parents)) or len(prefix) < width or any(c not in " +-" for c in prefix):
            return None
        removed = "-" in prefix
        self.remaining = max(0, self.remaining - int(not removed))
        for index, marker in enumerate(prefix):
            self.parents[index] = max(0, self.parents[index] - int(marker == ("-" if removed else " ")))
        kind = DiffKind.ADDED if "+" in prefix else DiffKind.REMOVED if removed else DiffKind.CONTEXT
        return kind, raw[width:]


def iter_diff_lines(text: str) -> Iterator[DiffLine]:
    path: str | None = None
    hunk: _Hunk | None = None
    for lineno, raw in enumerate(text.splitlines(), 1):
        if hunk is not None and (data := hunk.take(raw)) is not None:
            kind, body = data
            yield DiffLine(lineno, raw, kind, path, body)
            continue
        hunk = None
        if raw.startswith("diff "):
            path = None
        elif header := _HUNK.match(raw):
            hunk = _Hunk.from_header(header)
            yield DiffLine(lineno, raw, DiffKind.HUNK, path, raw, int(header["start"]))
            continue
        elif header := _FILE_HEADER.match(raw):
            path = header.group(1)
            yield DiffLine(lineno, raw, DiffKind.FILE, path, raw)
            continue
        elif path is not None and is_added_line(raw):
            yield DiffLine(lineno, raw, DiffKind.ADDED, path, raw[1:])
            continue
        yield DiffLine(lineno, raw, DiffKind.METADATA, path, raw)


def iter_added_lines(text: str) -> Iterator[DiffLine]:
    return (line for line in iter_diff_lines(text) if line.path is not None and line.kind is DiffKind.ADDED)
