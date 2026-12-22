"""The order one sweep pass reads open PRs in, and where the next pass resumes when the deadline cuts it short.

PRs of started tickets lead every pass. The rest are read oldest first, starting after the last one the previous
pass reached, so a set larger than one pass is covered across passes instead of re-reading the same head.
"""

from dataclasses import dataclass

from teatree.core.models.pull_request import PullRequest
from teatree.core.models.scan_cursor import ScanCursor
from teatree.loop.scanners.pr_sweep_reporting import pr_created_at
from teatree.loop.scanners.pr_sweep_types import PrSummary


def _cursor_scope(overlay: str) -> str:
    return f"pr_sweep:{overlay}"


def pr_key(pr: PrSummary) -> str:
    return f"{pr.slug}!{pr.number}"


def _oldest_first(prs: list[PrSummary]) -> list[PrSummary]:
    return sorted(prs, key=lambda row: (pr_created_at(row), row.slug, row.number))


@dataclass(frozen=True, slots=True)
class SweepOrder:
    """One pass's reading order: *started* PRs first, then *rest* resumed after the last pass's position."""

    overlay: str
    started: tuple[PrSummary, ...]
    rest: tuple[PrSummary, ...]

    @classmethod
    def for_pass(cls, listed: list[PrSummary], *, overlay: str) -> "SweepOrder":
        urls = [pr.url for pr in listed if pr.url]
        started_urls = set(PullRequest.objects.filter(url__in=urls).values_list("url", flat=True)) if urls else set()
        started = _oldest_first([pr for pr in listed if pr.url in started_urls])
        rest = _oldest_first([pr for pr in listed if pr.url not in started_urls])
        resumed = ScanCursor.objects.resumed(_cursor_scope(overlay), rest, key=pr_key)
        return cls(overlay=overlay, started=tuple(started), rest=tuple(resumed))

    @property
    def prs(self) -> tuple[PrSummary, ...]:
        return (*self.started, *self.rest)

    def record_stop(self, read: int, *, listed_all: bool) -> None:
        """Remember the last PR of the resumed part this pass read; a pass that read everything starts over next."""
        if read >= len(self.prs) and listed_all:
            ScanCursor.objects.finish(_cursor_scope(self.overlay))
        elif read > len(self.started):
            ScanCursor.objects.read(_cursor_scope(self.overlay), pr_key(self.rest[read - len(self.started) - 1]))
