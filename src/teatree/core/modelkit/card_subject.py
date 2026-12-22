"""What an owner card is about: the merge request, issue, ticket or factory matter its first line names."""

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import NotRequired, TypedDict

from teatree.core.modelkit.plain_sentence import shown_title

COLLEAGUE_REFUSAL = (
    "a colleague's merge request is reviewed, commented on and approved by the factory, never asked of the owner"
)

_WEB_LINK = re.compile(r"^https?://\S+$")
_NAMES_NOTHING = r"(?:pull request|merge request|mr|pr|ticket|issue|change|task|question|review|one|work)"
_GENERIC_TITLES = (
    re.compile(rf"^(?:this|that|the|a|an)\s+{_NAMES_NOTHING}$", re.IGNORECASE),
    re.compile(rf"^(?:{_NAMES_NOTHING}\s*)?[#!]?\d+$", re.IGNORECASE),
    re.compile(r"^[\w.-]+(?:/[\w.-]+)*[#!]\d+$"),
)


class SubjectKind(StrEnum):
    MERGE_REQUEST = "merge_request"
    ISSUE = "issue"
    TICKET = "ticket"
    FACTORY = "factory"


_LINKED_KINDS = {SubjectKind.MERGE_REQUEST: "merge request", SubjectKind.ISSUE: "issue"}
_UNTITLED = {SubjectKind.MERGE_REQUEST: "a merge request", SubjectKind.ISSUE: "an issue"}


class SubjectEvidence(TypedDict):
    kind: str
    title: str
    url: NotRequired[str]
    head: NotRequired[str]
    colleague: NotRequired[bool]


@dataclass(frozen=True, slots=True)
class CardSubject:
    kind: SubjectKind
    title: str
    url: str = ""
    head: str = field(default="", kw_only=True)
    colleague: bool = field(default=False, kw_only=True)

    def __post_init__(self) -> None:
        object.__setattr__(self, "title", shown_title(self.title))
        object.__setattr__(self, "url", self.url.strip())

    @classmethod
    def merge_request(cls, url: str, title: str, *, head: str = "", colleague: bool = False) -> "CardSubject":
        return cls(SubjectKind.MERGE_REQUEST, title, url, head=head, colleague=colleague)

    @classmethod
    def issue(cls, url: str, title: str) -> "CardSubject":
        return cls(SubjectKind.ISSUE, title, url)

    @classmethod
    def factory(cls, title: str) -> "CardSubject":
        return cls(SubjectKind.FACTORY, title)

    def problems(self) -> list[str]:
        problems: list[str] = []
        if not self.title:
            problems.append("the card names no subject title; name what it is about in words")
        elif any(pattern.match(self.title) for pattern in _GENERIC_TITLES):
            problems.append(f"the subject title {self.title!r} names nothing; use its real title")
        if (noun := _LINKED_KINDS.get(self.kind)) and not _WEB_LINK.match(self.url):
            problems.append(f"the {noun} the card is about needs its web link")
        if self.colleague:
            problems.append(COLLEAGUE_REFUSAL)
        return problems

    def link(self) -> str:
        """The subject as the card's second line: its title as a clickable link when it has one."""
        title = self.title or _UNTITLED.get(self.kind, "")
        named = f"<{self.url}|{title}>" if _WEB_LINK.match(self.url) else title
        at_head = f" at commit {self.head[:12]}" if self.head and self.kind is SubjectKind.MERGE_REQUEST else ""
        return f"{named}{at_head}"

    def line(self) -> str:
        return f"About: {self.link()}"

    def to_evidence(self) -> SubjectEvidence:
        evidence = SubjectEvidence(kind=self.kind.value, title=self.title)
        if self.url:
            evidence["url"] = self.url
        if self.head:
            evidence["head"] = self.head
        if self.colleague:
            evidence["colleague"] = True
        return evidence

    @classmethod
    def from_evidence(cls, raw: object) -> "CardSubject | None":
        if not isinstance(raw, Mapping) or raw.get("kind") not in set(SubjectKind):
            return None
        return cls(
            SubjectKind(raw["kind"]),
            str(raw.get("title", "")),
            str(raw.get("url", "")),
            head=str(raw.get("head", "")),
            colleague=raw.get("colleague") is True,
        )
