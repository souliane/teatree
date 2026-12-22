"""Unified-diff parsing shared by the relaxation scanners (``gate_relaxation``, ``debt_delta``)."""

import re
from dataclasses import dataclass, field
from typing import Final

# A diff ``+++ b/<path>`` header. The leading ``b/`` prefix git emits is
# stripped so ``path`` is the repo-relative file path.
_DIFF_NEW_FILE_RE: Final[re.Pattern[str]] = re.compile(r"^\+\+\+ b/(.+)$")
_NEW_HUNK_RANGE_RE: Final[re.Pattern[str]] = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")

# Single-line string-literal spans (optional r/b/f/u prefix). Blanked before the
# suppression scan so the gate never matches a ``noqa`` marker that lives INSIDE
# a string literal — e.g. this module's own regex-source matcher definitions.
_STRING_SPAN_RE: Final[re.Pattern[str]] = re.compile(r"""[rRbBfFuU]{0,2}('(?:[^'\\]|\\.)*'|"(?:[^"\\]|\\.)*")""")

# A config assignment (INI ``key =`` / TOML ``key = [``) and a section/table
# header. Used to track which config list the parser cursor sits inside across a
# diff hunk's context + added lines, so a quoted glob is judged by its ENCLOSING
# array rather than in isolation.
_ASSIGN_RE: Final[re.Pattern[str]] = re.compile(r"""^(?P<key>[A-Za-z0-9_.\-"']+?)\s*=\s*(?P<val>.*)$""")
_SECTION_RE: Final[re.Pattern[str]] = re.compile(r"^\[.*\]$")


@dataclass(frozen=True)
class FileDiff:
    """Added/removed line text for one file in a unified diff.

    ``added_list_key[i]`` mirrors ``added[i]``: the key of the config list that
    added line sits inside (``"omit"``, ``"exclude"``, …, ``""`` outside any),
    tracked from the diff's context so an element of one array is never mistaken
    for an element of another.
    """

    path: str
    added: list[str]
    removed: list[str]
    added_list_key: list[str]
    new_python_lines: list[tuple[str, bool]] = field(default_factory=list)
    new_hunk_ranges: list[tuple[int, int]] = field(default_factory=list)

    def python_source(self) -> tuple[str, set[int]]:
        if self.new_hunk_ranges != [(1, len(self.new_python_lines))]:
            message = f"Read {self.path} with complete Python diff context before scanning suppressions."
            raise ValueError(message)
        source = "\n".join(line for line, _ in self.new_python_lines)
        added_lines = {i for i, (_, added) in enumerate(self.new_python_lines, start=1) if added}
        return source, added_lines


def blank_string_literals(line: str) -> str:
    """Return ``line`` with single-line string-literal contents blanked to spaces.

    So a ``# noqa`` inside a string literal (this module's own matcher source,
    a test fixture) is not mistaken for a real trailing suppression comment.
    """
    return _STRING_SPAN_RE.sub(lambda m: m.group(0)[0] + " " * (len(m.group(0)) - 2) + m.group(0)[-1], line)


def parse_diff(diff: str) -> list[FileDiff]:
    """Group a unified diff into per-file added / removed line text.

    Diff and index/hunk metadata lines (``+++``/``---``/``@@``) are excluded;
    only genuine ``+``/``-`` body lines are collected, with the leading marker
    stripped. A ``+++ /dev/null`` header (a deleted file) resets the accumulator so
    the deleted file's ``-`` lines never bleed into the previous file's removed
    bucket. Each added line records the config list it sits inside
    (``added_list_key``), tracked from the new-file line sequence (context +
    added lines) so the list-entry matchers are array-context aware. A file with
    neither added nor removed lines is omitted.
    """
    by_path: dict[str, FileDiff] = {}
    current: FileDiff | None = None
    list_key = ""
    in_hunk = False
    for raw in diff.split("\n"):
        if raw.startswith("diff --git "):
            current = None
            in_hunk = False
            continue
        if current is not None and raw.startswith("@@"):
            current.new_hunk_ranges.append(_new_hunk_range(raw))
            list_key = _advance_list(_hunk_heading(raw), "")
            in_hunk = True
            continue
        new_match = _DIFF_NEW_FILE_RE.match(raw)
        if not in_hunk and new_match:
            path = new_match.group(1)
            current = by_path.setdefault(path, FileDiff(path=path, added=[], removed=[], added_list_key=[]))
            list_key = ""
            continue
        if current is None or not in_hunk:
            continue
        if raw.startswith("-"):
            current.removed.append(raw[1:])
            continue
        if not raw.startswith((" ", "+")):
            continue
        body = raw[1:]
        added = raw.startswith("+")
        if current.path.endswith(".py"):
            current.new_python_lines.append((body, added))
        if added:
            current.added.append(body)
            current.added_list_key.append(list_key)
        list_key = _advance_list(body, list_key)
    return [fd for fd in by_path.values() if fd.added or fd.removed]


def _new_hunk_range(header: str) -> tuple[int, int]:
    bounds = _NEW_HUNK_RANGE_RE.match(header)
    return (int(bounds[1]), int(bounds[2] or 1)) if bounds else (0, 0)


def _hunk_heading(raw: str) -> str:
    """The enclosing declaration git appends after a hunk's ``@@ … @@``.

    A hunk gap loses the array the cursor was inside, and an entry appended to a long
    ``omit`` list sits far below its opener — but git's own hunk heading names that
    opener, so the enclosing array is recoverable instead of assumed absent.
    """
    return raw.partition("@@")[2].partition("@@")[2].strip()


def _advance_list(line: str, list_key: str) -> str:
    """Return the key of the config list the cursor is inside AFTER *line*, ``""`` outside any.

    Handles the TOML array form (``key = [ … ]``, closed by ``]``) and the INI
    multi-line ``omit =`` form (indented values, ended by a blank line, a new
    ``[section]``, or a new ``key =`` assignment). Any assignment ends the list
    the cursor was in, so one array's elements are never counted as another's.
    """
    stripped = _without_comment(line).strip()
    if not stripped and line.strip():
        return list_key
    if not stripped or _SECTION_RE.match(stripped):
        return ""  # a blank line ends an INI multi-line list; a new `[section]`/table ends any list
    assign = _ASSIGN_RE.match(stripped)
    if assign:
        key = assign.group("key").strip("\"'").rsplit(".", 1)[-1]
        val = assign.group("val")
        opens = "[" in val and "]" not in val
        return key if opens or (key == "omit" and "[" not in val) else ""
    if list_key:
        return "" if "]" in stripped else list_key  # a TOML array element; a `]` closes the array
    return ""


def _without_comment(line: str) -> str:
    """``line`` up to its trailing ``#`` comment, so a ``]`` written in a comment never closes an array."""
    hash_idx = blank_string_literals(line).find("#")
    return line if hash_idx < 0 else line[:hash_idx]
