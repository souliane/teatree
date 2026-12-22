"""Added source lines and their new-file coordinates in Git and forge patches."""

import codecs
import os
import re
from collections.abc import Iterator

_HUNK_HEADER = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


def _new_path(header: str) -> str | None:
    name = header.partition("\t")[0]
    if name.startswith('"') and name.endswith('"'):
        # Git C-quotes path bytes, including UTF-8 bytes written as octal escapes.
        name = os.fsdecode(codecs.escape_decode(os.fsencode(name[1:-1]))[0])
    return name[2:] if name.startswith("b/") else None


def _shown_rows(diff: str) -> Iterator[tuple[str | None, int, str, bool]]:
    """Each new-file line a hunk shows, added or context, as ``(path, number, text, added)``."""
    path = None
    number = end = 0
    for line in diff.split("\n"):
        if line.startswith("diff --git "):
            path = None
            number = end = 0
        elif hunk := _HUNK_HEADER.match(line):
            number = int(hunk[1])
            end = number + int(hunk[2] or 1)
        elif number < end:
            if not line or line.startswith((" ", "+")):
                yield path, number, line[1:], line.startswith("+")
                number += 1
        elif line.startswith("+++ "):
            path = _new_path(line[4:])


def _added_rows(diff: str) -> Iterator[tuple[str | None, int, str]]:
    return ((path, number, text) for path, number, text, added in _shown_rows(diff) if added)


def added_lines(diff_text: str) -> dict[int, str]:
    """Added text by new-file line number for a single file, including headerless forge patches."""
    return {number: text for _, number, text in _added_rows(diff_text)}


def is_added_line(patch: str | None, line: int) -> bool:
    """Whether *line* is an added line of *patch*."""
    return patch is not None and line in added_lines(patch)


def is_shown_line(patch: str | None, line: int) -> bool:
    """Whether *line* is a new-file line a hunk of *patch* shows, added or context: GitHub anchors a comment there."""
    return patch is not None and any(number == line for _, number, _, _ in _shown_rows(patch))


def added_lines_by_file(diff: str) -> dict[str, set[int]]:
    """New-file line numbers grouped by the destination path in a Git diff."""
    result: dict[str, set[int]] = {}
    for path, number, _ in _added_rows(diff):
        if path is not None:
            result.setdefault(path, set()).add(number)
    return result
