"""Compose normative issue notes into the current Markdown specification."""

import re
from dataclasses import dataclass
from enum import StrEnum

from teatree.utils.markdown_tokens import markdown_tokens
from teatree.visibility import marker


class NotePurpose(StrEnum):
    """Why a note is being recorded — the closed set that decides body vs comment.

    The first four are NORMATIVE: they change what the ticket asks for, so they
    belong in the description where a lane reads them. ``status`` and ``evidence``
    report on work rather than specifying it, so they stay comments (outside a
    sweep).
    """

    REQUIREMENT = "requirement"
    CHANGE_REQUEST = "change_request"
    SCOPE_CHANGE = "scope_change"
    DECISION = "decision"
    STATUS = "status"
    EVIDENCE = "evidence"


_HEADINGS = {
    NotePurpose.REQUIREMENT: ("Requirement added", "Requirements"),
    NotePurpose.CHANGE_REQUEST: ("Change request", "Requested changes"),
    NotePurpose.SCOPE_CHANGE: ("Scope change", "Scope"),
    NotePurpose.DECISION: ("Decision", "Decisions"),
}
NORMATIVE_PURPOSES = frozenset(_HEADINGS)
_LEGACY_HEADINGS = dict(_HEADINGS.values())


_MARKER_PREFIX = f"<!-- {marker('hygiene')}:"
_RECEIPT = re.compile(re.escape(_MARKER_PREFIX) + r"[0-9a-f]{16} -->")
_DATED_WRAPPER = re.compile(r"## ([^\n]+) \(\d{4}-\d{2}-\d{2}\)[ \t]*\r?(?:\n|$)")


def dated_wrapper(text: str) -> re.Match[str] | None:
    """The dated heading that opens *text*, as descriptions written before sections lost their date carry it."""
    return _DATED_WRAPPER.match(text)


def section_marker(digest: str) -> str:
    """The idempotency marker embedded in an appended section."""
    return f"{_MARKER_PREFIX}{digest} -->"


@dataclass(frozen=True)
class DescriptionSection:
    """An attributed description edit, with a stable identity for retries.

    ``action`` is the ``IssueDraft.action`` twin: one scrub serves both the leak gate
    and a ``SendAudit`` row that says WHICH writer appended, instead of every append
    in the system looking alike.
    """

    heading: str
    body: str
    action: str = "issue_description_append"
    identity: str = ""
    spec_heading: str = ""
    contiguous: bool = False

    @classmethod
    def for_note(cls, purpose: NotePurpose, content: str) -> "DescriptionSection":
        old, current = _HEADINGS[purpose]
        return cls(heading=old, body=content, action=f"issue_note_{purpose.value}", spec_heading=current)


@dataclass(frozen=True)
class _Section:
    title: str
    start: int
    body: int
    level: str


def _headings(text: str) -> list[_Section]:
    tokens = markdown_tokens(text)
    return [
        _Section(tokens[index + 1].content, token.map[0], token.map[1], token.tag)
        for index, token in enumerate(tokens)
        if token.type == "heading_open" and token.level == 0 and token.tag in {"h1", "h2"} and token.map
    ]


def _join(*parts: str) -> str:
    return "\n\n".join(part.strip("\r\n") for part in parts if part.strip("\r\n"))


def _before_receipts(lines: list[str], start: int, end: int) -> int:
    while end > start:
        line = lines[end - 1].strip()
        if line and not _RECEIPT.fullmatch(line):
            break
        end -= 1
    return end


def _migrate_wrappers(text: str) -> str:
    """Fold previously marked amendments into the current specification, retaining retry receipts."""
    markers = [
        token.map[0]
        for token in markdown_tokens(text)
        if token.type == "html_block" and token.level == 0 and token.map and _RECEIPT.fullmatch(token.content.strip())
    ]
    if not markers:
        return text
    lines = text.splitlines(keepends=True)
    current = "".join(lines[: markers[0]])
    receipts = []
    for start, stop in zip(markers, [*markers[1:], len(lines)], strict=True):
        fragment = "".join(lines[start + 1 : stop]).lstrip()
        wrapper = dated_wrapper(fragment)
        if wrapper and (title := _LEGACY_HEADINGS.get(wrapper[1])):
            current = _apply_sections(current, fragment[wrapper.end() :], title, additive=False)
            receipts.append(lines[start].strip())
        else:
            current = _join(current, "".join(lines[start:stop]))
    return _join(current, *receipts) if receipts else text


def _put(current: str, title: str, body: str, *, additive: bool) -> str:
    sections = _headings(current)
    matches = [i for i, section in enumerate(sections) if section.level == "h2" and section.title == title]
    if len(matches) != 1:
        return _join(current, f"## {title}", body)
    index = matches[0]
    section = sections[index]
    lines = current.splitlines(keepends=True)
    end = sections[index + 1].start if index + 1 < len(sections) else len(lines)
    end = _before_receipts(lines, section.body, end)
    before = "".join(lines[: end if additive else section.body])
    return _join(before, body, "".join(lines[end:]))


def _self_headed(text: str) -> list[_Section]:
    sections = _headings(text)
    lines = text.splitlines(keepends=True)
    if sections and all(edit.level == "h2" for edit in sections) and not "".join(lines[: sections[0].start]).strip():
        return sections
    return []


def _apply_sections(current: str, text: str, fallback_heading: str, *, additive: bool) -> str:
    lines = text.splitlines(keepends=True)
    sections = _self_headed(text)
    for index, edit in enumerate(sections):
        end = sections[index + 1].start if index + 1 < len(sections) else len(lines)
        current = _put(current, edit.title, "".join(lines[edit.body : end]), additive=additive)
    if not sections and text.strip():
        current = _put(current, fallback_heading, text, additive=True)
    return current


def rewrite_specification(current: str, text: str, *, section: DescriptionSection, receipt: str) -> str:
    if section.spec_heading:
        current = _migrate_wrappers(current)
        return _join(_apply_sections(current, text, section.spec_heading, additive=False), receipt)
    if section.contiguous:
        appended = f"{receipt}\n\n{text.strip()}"
        return f"{current}\n\n{appended}" if current else appended
    if _self_headed(text):
        return _join(_apply_sections(current, text, section.heading, additive=True), receipt)
    return _put(current, section.heading, _join(receipt, text), additive=True)
