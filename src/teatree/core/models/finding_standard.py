"""Structured findings and the shared blocking versus NIT review standard."""

import re
from dataclasses import dataclass
from enum import StrEnum
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, NotRequired, TypedDict

from teatree.core.modelkit.finding_anchor import finding_anchor
from teatree.core.review import severity_words

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Mapping

    from teatree.core.models.critic_points import CriticPoint


BLOCKING_SEVERITIES = severity_words.BLOCKING


class FindingKind(StrEnum):
    BLOCKING = "blocking"
    NIT = "nit"
    NOTE = "note"


class FindingSubject(StrEnum):
    """What a finding is about. A stored finding without a subject is about the code."""

    CODE = "code"
    MR_DESCRIPTION = "mr_description"
    COMMIT_MESSAGE = "commit_message"


NON_CODE_SUBJECTS = frozenset({FindingSubject.MR_DESCRIPTION, FindingSubject.COMMIT_MESSAGE})


class FindingNecessity(StrEnum):
    """Whether the change is wrong without the fix. A stored finding that does not say is read as required."""

    REQUIRED = "required"
    OPTIONAL = "optional"


class FindingScope(StrEnum):
    """Whether the change introduces the defect or touches the lines carrying it. Unsaid is read as in_change."""

    IN_CHANGE = "in_change"
    OUTSIDE_CHANGE = "outside_change"


#: The two answers a reviewer gives on every finding, as the verdict example shows them.
NECESSITY_AND_SCOPE_CHOICES = (
    '"necessity": '
    + "|".join(f'"{choice}"' for choice in FindingNecessity)
    + ', "scope": '
    + "|".join(f'"{choice}"' for choice in FindingScope)
)

FINDING_STANDARD = (
    "BLOCKING: a code defect in the diff: wrong behaviour, shipped behaviour no test pins, a vacuous test, "
    "a test shown redundant by mutation, a duplicated definition introduced by the diff, a caller the diff leaves "
    "inconsistent with the rule it changes, or a red required check. "
    "NIT: wording, naming, comment placement, ordering, missing docstrings, style, low severity, and anything about "
    "prose (documentation, the MR description, a commit message), except a defect in a documentation file that the "
    "change must fix and that you reproduced, which is BLOCKING. "
    "NOTE: a venue cannot read or run a check, or documentation suggests a defect without executed reproduction. "
    "Only BLOCKING findings may fail a critic item or make the verdict hold. "
    "On the factory's own change, the coder fixes every NIT on the code before the change is pushed; once its "
    "merge request is open, a NIT is recorded only, never posted and never fixed. A NOTE is never sent back to "
    "the coder. A finding you call BLOCKING and required without a reproduction is recorded as a NOTE, and the coder "
    "checks first whether it is true."
)


def normalize_finding_kind(kind: str, severity: str) -> str:
    normalized = kind.strip().lower()
    if severity.strip().lower() in BLOCKING_SEVERITIES:
        return FindingKind.BLOCKING
    if normalized == FindingKind.NIT:
        return FindingKind.NIT
    if normalized == FindingKind.NOTE:
        return FindingKind.NOTE
    return FindingKind.BLOCKING


PLANNING_BASIS = "planning"
RUBRIC_ROW_BASIS = "rubric_row"
DESCRIPTION_ROW_BASIS = "description_row"
#: The bases only the factory writes: such a finding restates a plan row, so no person reads it on a merge request.
FACTORY_BASES = frozenset({PLANNING_BASIS, RUBRIC_ROW_BASIS, DESCRIPTION_ROW_BASIS})
LOW_SEVERITIES = severity_words.LOW
SAFETY_SEVERITIES = severity_words.SAFETY
PROSE_SUFFIXES = frozenset({".md", ".markdown", ".mdx", ".rst", ".adoc"})


class FindingDict(TypedDict):
    """The JSONField-serialised shape of one :class:`Finding`."""

    severity: str
    summary: str
    file: str
    line: int
    kind: str
    basis: NotRequired[str]
    citation: NotRequired[str]
    reproduction: NotRequired[str]
    subject: NotRequired[str]
    necessity: NotRequired[str]
    scope: NotRequired[str]
    unproved_blocker: NotRequired[bool]


def _known(value: str, choices: type[StrEnum]) -> str:
    stated = value.strip().lower()
    return stated if stated in {choice.value for choice in choices} else ""


def _coerce_line(value: object) -> int:
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return 0


@dataclass(frozen=True, slots=True)
class Finding:
    """One structured cold-review finding: severity + ``file:line`` + summary."""

    severity: str
    summary: str
    file: str = ""
    line: int = 0
    kind: str = ""
    basis: str = ""
    citation: str = ""
    reproduction: str = ""
    subject: str = ""
    necessity: str = ""
    scope: str = ""
    #: Called blocking by its reviewer and read as a note, because it is the change's to fix but shown by nothing.
    unproved_blocker: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "necessity", _known(self.necessity, FindingNecessity))
        object.__setattr__(self, "scope", _known(self.scope, FindingScope))
        subject = self.subject.strip().lower()
        object.__setattr__(self, "subject", subject if subject in NON_CODE_SUBJECTS else "")
        kind = normalize_finding_kind(self.kind, self.severity)
        unproved = self.unproved_blocker
        if kind == FindingKind.BLOCKING and self.basis != PLANNING_BASIS:
            unproved = not self.reproduction.strip() and self._is_the_changes_to_fix()
            kind, severity = self._kind_it_may_hold_as()
            object.__setattr__(self, "severity", severity)
        object.__setattr__(self, "kind", kind)
        object.__setattr__(self, "unproved_blocker", unproved and kind == FindingKind.NOTE)

    def as_dict(self) -> FindingDict:
        data: FindingDict = {
            "severity": self.severity,
            "summary": self.summary,
            "file": self.file,
            "line": self.line,
            "kind": self.kind,
        }
        if self.basis:
            data["basis"] = self.basis
        if self.citation:
            data["citation"] = self.citation
        if self.reproduction:
            data["reproduction"] = self.reproduction
        if self.subject:
            data["subject"] = self.subject
        if self.necessity:
            data["necessity"] = self.necessity
        if self.scope:
            data["scope"] = self.scope
        if self.unproved_blocker:
            data["unproved_blocker"] = True
        return data

    @classmethod
    def from_dict(cls, raw: "Mapping[str, object]") -> "Finding":
        return cls(
            severity=str(raw.get("severity", "")),
            summary=str(raw.get("summary", "")),
            file=str(raw.get("file", "")),
            line=_coerce_line(raw.get("line")),
            kind=str(raw.get("kind", "")),
            basis=str(raw.get("basis", "")),
            citation=str(raw.get("citation", "")),
            reproduction=str(raw.get("reproduction") or ""),
            subject=str(raw.get("subject") or ""),
            necessity=str(raw.get("necessity") or ""),
            scope=str(raw.get("scope") or ""),
            unproved_blocker=raw.get("unproved_blocker") is True,
        )

    def _kind_it_may_hold_as(self) -> tuple[str, str]:
        unproved = not self.reproduction.strip() and self.basis in {"documentation", "venue_limit"}
        outside = self.scope == FindingScope.OUTSIDE_CHANGE and not self._is_about_safety()
        if unproved or outside:
            return FindingKind.NOTE, "note"
        if self.necessity == FindingNecessity.OPTIONAL and not self._is_about_safety():
            return FindingKind.NIT, "nit"
        if self._is_low_severity() or (self._is_about_a_prose_file() and not self.reproduction.strip()):
            return FindingKind.NOTE, self.severity
        return FindingKind.BLOCKING, self.severity

    def _is_the_changes_to_fix(self) -> bool:
        """Whether the reviewer's own answers leave it the change's defect: not optional, outside, low or a text's."""
        answered_away = self.necessity == FindingNecessity.OPTIONAL or self.scope == FindingScope.OUTSIDE_CHANGE
        lets_go = (answered_away and not self._is_about_safety()) or self._is_low_severity()
        return not lets_go and not self.is_about_description_or_commit_message()

    def _is_low_severity(self) -> bool:
        return self.severity.strip().lower() in LOW_SEVERITIES

    def _is_about_a_prose_file(self) -> bool:
        file = self.file.strip().lower()
        return bool(file) and PurePosixPath(file).suffix in PROSE_SUFFIXES and not self._is_about_safety()

    def _is_about_safety(self) -> bool:
        return self.severity.strip().lower() in SAFETY_SEVERITIES

    def is_about_description_or_commit_message(self) -> bool:
        return self.subject in NON_CODE_SUBJECTS

    def location(self) -> str:
        return finding_anchor(self.file, self.line) or "(MR-level)"

    def describe(self) -> str:
        return f"[{self.severity}] {self.location()} — {self.summary}"


_UNOPENED_MERGE_REQUEST = re.compile(
    r"\s*(?:rubric\s*#?\d+\s*(?:unmet)?\s*[:-]\s*)?(?:there is\s+)?no\s+(?:merge request|MR|pull request|PR)"
    r"(?:\s+head)?(?:\s+(?:pipeline|description))?(?:\s+(?:exists|yet))*\s*[.!]?\s*",
    re.IGNORECASE,
)
_RUBRIC_ROW = r"\s*(?:rubric\s*#?\d+\s*(?:unmet)?\s*[:-]\s*)?"
_MERGE_REQUEST_BODY = r"(?:MR|merge request|PR|pull request)[- ]?(?:body|description)"
_MISSING_FROM_THE_MERGE_REQUEST_BODY = re.compile(
    rf"{_RUBRIC_ROW}(?:the\s+)?(?:{_MERGE_REQUEST_BODY}(?:\s+[\w-]+){{0,4}}|(?:[\w-]+\s+){{0,4}}"
    rf"(?:in|on)\s+the\s+{_MERGE_REQUEST_BODY})\s+is\s+(?:missing|absent)\s*[.!]?\s*",
    re.IGNORECASE,
)


def asks_to_block(row: "Mapping[str, object]") -> bool:
    """Whether *row* is returned as blocking, before its rationale is weighed."""
    return normalize_finding_kind(str(row.get("kind", "")), str(row.get("severity", ""))) == FindingKind.BLOCKING


def is_blocking(finding: "Finding | CriticPoint") -> bool:
    if isinstance(finding, Finding) and finding.subject in NON_CODE_SUBJECTS:
        return False
    return finding.kind == FindingKind.BLOCKING


def is_code_nit(finding: Finding) -> bool:
    """A NIT the factory's own review sends back to the coder before the push: one about the code."""
    return finding.kind == FindingKind.NIT and finding.subject not in NON_CODE_SUBJECTS


def restates_a_plan_row(finding: Finding) -> bool:
    return finding.basis in FACTORY_BASES


def none_blocking(findings: "Iterable[Finding]") -> bool:
    return not any(is_blocking(finding) for finding in findings)


def cites_the_unopened_merge_request(finding: Finding) -> bool:
    """Whether *finding* only says the MR, or something its body must carry, does not exist yet."""
    return any(
        pattern.fullmatch(finding.summary) is not None
        for pattern in (_UNOPENED_MERGE_REQUEST, _MISSING_FROM_THE_MERGE_REQUEST_BODY)
    )


def rests_only_on(findings: "Iterable[Finding]", bases: "Collection[str]") -> bool:
    blocking = [finding for finding in findings if is_blocking(finding)]
    return bool(blocking) and all(finding.basis in bases for finding in blocking)
