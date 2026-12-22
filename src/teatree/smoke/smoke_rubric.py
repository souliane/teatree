"""The smoke rubric file: one fixed path, one row type, written by the run and read again after the merge."""

import re
from collections import Counter
from collections.abc import Collection
from dataclasses import dataclass, replace
from typing import Final

PATH = "docs/smoke/SMOKE_RUBRIC.md"
WORKED, FAILED, BLOCKED, NOT_TESTABLE = "worked", "failed", "blocked", "not testable yet"
RESULTS = (WORKED, FAILED, BLOCKED, NOT_TESTABLE)
NEEDS_FIX = frozenset({FAILED, BLOCKED})
PROBE_ROWS: Final = {"read": "read", "write-back": "write"}
_EXIT_CODES: Final = {WORKED: 0, FAILED: 1, BLOCKED: 2}
COLUMNS = ("Id", "Capability", "Tested", "Result", "Evidence", "How to fix")
HEADER_FIELDS = ("Run", "Date", "Image", "Instance")
#: Wording that describes how a credential or a guard behaves; a rubric cell holding any of it is withheld.
GUARD_WORDING: Final = ("fixed rule", "guard rule", "credential out", "send a credential", "push credential", "leak")
WITHHELD = "withheld: say what was refused or absent and how to fix it"
WORDING_RULE = (
    "In Tested, Evidence and How to fix, name what was refused or absent (the verb, the tool or the setting) and how "
    "to fix it, in neutral words; never describe how a credential or a guard rule behaves."
)

_HEADER_LINE = re.compile(rf"^- ({'|'.join(HEADER_FIELDS)}): (.*)$", re.MULTILINE)
_UNESCAPED_PIPE = re.compile(r"(?<!\\)\|")


@dataclass(frozen=True, slots=True)
class Header:
    run: str
    date: str
    image: str
    instance: str


@dataclass(frozen=True, slots=True)
class Entry:
    id: str
    capability: str
    tested: str
    result: str
    evidence: str
    fix: str

    def __post_init__(self) -> None:
        for name in ("tested", "evidence", "fix"):
            if any(phrase in getattr(self, name).casefold() for phrase in GUARD_WORDING):
                object.__setattr__(self, name, WITHHELD)


@dataclass(frozen=True, slots=True)
class Rubric:
    header: Header
    entries: tuple[Entry, ...]

    @property
    def totals(self) -> dict[str, int]:
        counted = Counter(entry.result for entry in self.entries)
        return {result: counted[result] for result in RESULTS}

    @property
    def needing_a_fix(self) -> tuple[Entry, ...]:
        return tuple(entry for entry in self.entries if entry.result in NEEDS_FIX)

    def with_entries(self, *entries: Entry) -> "Rubric":
        """This rubric with each of *entries* in the place of the entry of its id, or at the end when it has none."""
        replacing = {entry.id: entry for entry in entries}
        kept = tuple(replacing.pop(entry.id, entry) for entry in self.entries)
        return Rubric(self.header, (*kept, *replacing.values()))

    def as_specified(self, targets: Collection[str]) -> "Rubric":
        """Each row of a function not built yet (*targets*) that did not work recorded not testable yet: no fault."""
        return Rubric(
            self.header,
            tuple(
                replace(entry, result=NOT_TESTABLE, evidence=f"a target, not built yet: {entry.evidence}")
                if entry.id in targets and entry.result in NEEDS_FIX
                else entry
                for entry in self.entries
            ),
        )


def _cell(text: str) -> str:
    return " ".join(text.split()).replace("|", "\\|")


def render(rubric: Rubric) -> str:
    header = rubric.header
    lines = [
        "# Smoke rubric",
        "",
        f"- Run: {header.run}",
        f"- Date: {header.date}",
        f"- Image: {header.image}",
        f"- Instance: {header.instance}",
        f"- Totals: {', '.join(f'{result} {count}' for result, count in rubric.totals.items())}",
        "",
        f"| {' | '.join(COLUMNS)} |",
        f"|{' --- |' * len(COLUMNS)}",
    ]
    lines += [
        f"| {' | '.join(_cell(cell) for cell in (e.id, e.capability, e.tested, e.result, e.evidence, e.fix))} |"
        for e in rubric.entries
    ]
    return "\n".join(lines) + "\n"


def _row(line: str) -> Entry | None:
    if not line.lstrip().startswith("|"):
        return None
    cells = [cell.strip().replace("\\|", "|") for cell in _UNESCAPED_PIPE.split(line.strip())[1:-1]]
    if len(cells) != len(COLUMNS) or not cells[0] or cells[3] not in RESULTS:
        return None
    return Entry(*cells)


def parse(text: str) -> Rubric:
    named = dict(_HEADER_LINE.findall(text))
    header = Header(*(named.get(field, "") for field in HEADER_FIELDS))
    return Rubric(header, tuple(entry for line in text.splitlines() if (entry := _row(line)) is not None))


@dataclass(frozen=True, slots=True)
class ProbeResult:
    """One probe's answer: its rubric result, the evidence behind it, and how to fix it when it did not work."""

    result: str
    evidence: str
    fix: str = ""

    @property
    def exit_code(self) -> int:
        return _EXIT_CODES[self.result]

    def render(self) -> str:
        return (
            "\n".join([self.result, f"evidence: {self.evidence}", *([f"fix: {self.fix}"] if self.fix else [])]) + "\n"
        )
