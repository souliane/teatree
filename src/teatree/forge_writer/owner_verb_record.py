"""What the writer's own log says of its approve and merge verbs: each row must name who, what and the head."""

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Self

from teatree.forge_writer.identity_kind import PERSON_IDENTITY_KIND
from teatree.forge_writer.owner_request import Verb

LOG_ROWS_ASKED = 500
_VERBS = frozenset(verb.value for verb in Verb)
_REFUSED = "refused"
_HEAD_SHOWN = 12


@dataclass(frozen=True, slots=True)
class _WrittenPerson:
    account: str = ""
    recorded_by: str = ""

    @classmethod
    def of(cls, written_as: object) -> Self:
        try:
            written = json.loads(str(written_as or ""))
        except ValueError:
            return cls()
        if not isinstance(written, dict) or written.get("identity_kind") != PERSON_IDENTITY_KIND:
            return cls()
        return cls(account=str(written.get("account") or ""), recorded_by=str(written.get("recorded_by") or ""))


@dataclass(frozen=True, slots=True)
class OwnerVerbRow:
    kind: str
    status: str
    project: str
    item: str
    head: str
    run: str
    account: str
    recorded_by: str = ""

    @classmethod
    def of(cls, entry: Mapping[str, object]) -> Self:
        written = _WrittenPerson.of(entry.get("written_as"))
        return cls(
            kind=str(entry.get("kind") or ""),
            status=str(entry.get("status") or ""),
            project=str(entry.get("project") or ""),
            item=str(entry.get("item") or ""),
            head=str(entry.get("head_sha") or ""),
            run=str(entry.get("run_id") or ""),
            account=written.account,
            recorded_by=written.recorded_by,
        )

    @property
    def lacks(self) -> list[str]:
        identity_missing = self.status != _REFUSED and not self.account
        wanted = (("head", not self.head), ("run", not self.run), ("identity", identity_missing))
        return [name for name, missing in wanted if missing]

    def render(self) -> str:
        lacks = self.lacks
        shown = (
            "head " + (self.head[:_HEAD_SHOWN] or "-"),
            "as " + (self.account or "-"),
            "run " + (self.run or "-"),
            *((f"recorded by {self.recorded_by}",) if self.recorded_by else ()),
            *((f"lacks {', '.join(lacks)}",) if lacks else ()),
        )
        return "\t".join(("GAP" if lacks else "PASS", self.kind, self.status, f"{self.project} {self.item}", *shown))


@dataclass(frozen=True, slots=True)
class OwnerVerbReport:
    rows: tuple[OwnerVerbRow, ...]

    @classmethod
    def of(cls, entries: Iterable[Mapping[str, object]]) -> Self:
        return cls(tuple(OwnerVerbRow.of(entry) for entry in entries if entry.get("kind") in _VERBS))

    @property
    def gaps(self) -> int:
        return sum(1 for row in self.rows if row.lacks)

    @property
    def passed(self) -> bool:
        return bool(self.rows) and not self.gaps

    @property
    def summary(self) -> str:
        if not self.rows:
            return "GAP no approve or merge row is in the writer's latest log rows"
        if self.gaps:
            return f"GAP {self.gaps} of {len(self.rows)} rows lack who, what or the head"
        return f"PASS {len(self.rows)} approve and merge rows each name who, what and the head"

    def lines(self) -> list[str]:
        return [*(row.render() for row in self.rows), self.summary]
