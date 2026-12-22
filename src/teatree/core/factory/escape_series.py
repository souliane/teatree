"""Every recorded gate escape per local day, read off the audited escape rows the gates write."""

import datetime as dt
import re
from collections import Counter
from dataclasses import dataclass
from typing import TypedDict

from django.utils import timezone

from teatree.core.models.gate_escape import GateEscape
from teatree.url_classify import find_forge_urls

_ISSUE_NUMBER = re.compile(r"#\d+")


@dataclass(frozen=True, slots=True)
class Escape:
    gate: str
    session_id: str
    reason: str
    at: dt.datetime

    @property
    def disposed(self) -> bool:
        """Whether the reason names the issue or merge request that carries the missing capability."""
        return bool(find_forge_urls(self.reason)) or _ISSUE_NUMBER.search(self.reason) is not None


class EscapeDayRow(TypedDict):
    day: str
    escapes: int
    escapes_without_disposition: int
    escapes_per_gate: dict[str, int]
    escapes_per_session: dict[str, int]
    reasons: dict[str, list[str]]


@dataclass(frozen=True, slots=True)
class EscapeDay:
    day: dt.date
    escapes: tuple[Escape, ...]

    def per_gate(self) -> dict[str, int]:
        return dict(Counter(escape.gate for escape in self.escapes))

    def per_session(self) -> dict[str, int]:
        return dict(Counter(escape.session_id for escape in self.escapes))

    def without_disposition(self) -> int:
        return sum(not escape.disposed for escape in self.escapes)

    def as_dict(self) -> EscapeDayRow:
        reasons: dict[str, list[str]] = {}
        for escape in self.escapes:
            reasons.setdefault(escape.gate, []).append(escape.reason)
        return {
            "day": self.day.isoformat(),
            "escapes": len(self.escapes),
            "escapes_without_disposition": self.without_disposition(),
            "escapes_per_gate": self.per_gate(),
            "escapes_per_session": self.per_session(),
            "reasons": reasons,
        }

    def line(self) -> str:
        return (
            f"{self.day.isoformat()}: {len(self.escapes)} gate escapes ({self.without_disposition()} without a filed "
            f"disposition) over {len(self.per_session())} sessions"
        )


def daily_series(days: int = 7, *, now: dt.datetime | None = None) -> list[EscapeDay]:
    """One entry per local day, oldest first, the quiet days included."""
    today = timezone.localdate(now or timezone.now())
    first = today - dt.timedelta(days=days - 1)
    by_day: dict[dt.date, list[Escape]] = {}
    for row in GateEscape.objects.filter(issued_at__date__gte=first).order_by("issued_at", "pk"):
        at = timezone.localtime(row.issued_at)
        by_day.setdefault(at.date(), []).append(Escape(row.gate, row.session_id, row.reason, at))
    return [
        EscapeDay(day, tuple(by_day.get(day, ())))
        for day in (first + dt.timedelta(days=offset) for offset in range(days))
    ]
