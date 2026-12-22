from dataclasses import dataclass
from typing import TYPE_CHECKING, Self

if TYPE_CHECKING:
    from teatree.core.models.deferred_question import DeferredQuestion

PROPOSAL_KEY = "start_proposal"


@dataclass(frozen=True, slots=True)
class Proposal:
    url: str
    title: str
    requester: str
    summary: str
    prechecks: tuple[str, ...]
    notes: tuple[str, ...]
    stale: bool
    labels: tuple[str, ...] = ()

    @classmethod
    def from_row(cls, row: "DeferredQuestion") -> Self | None:
        data = row.evidence.get(PROPOSAL_KEY) if isinstance(row.evidence, dict) else None
        if not isinstance(data, dict) or not isinstance(data.get("url"), str):
            return None
        return cls(
            url=data["url"],
            title=str(data.get("title", "")),
            requester=str(data.get("requester", "")),
            summary=str(data.get("summary", "")),
            prechecks=tuple(str(line) for line in data.get("prechecks", ())),
            notes=tuple(str(line) for line in data.get("notes", ())),
            stale=bool(data.get("stale")),
            labels=tuple(str(label) for label in data.get("labels", ())),
        )
