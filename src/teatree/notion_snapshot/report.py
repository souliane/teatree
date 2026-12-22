"""Resolve the two sides of a window and assemble the diff for every page in it.

The rule the rest of the command is built around: a baseline that does not
predate the requested cutoff is a REFUSAL, not a nearest-match. Silently using
the oldest capture and captioning it with the requested date is how a report
claims to answer a question it never looked at.
"""

from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from typing import TypedDict

from teatree.notion_snapshot.blocks import parse_blocks
from teatree.notion_snapshot.diff import ChangedBlock, diff_blocks
from teatree.notion_snapshot.store import (
    MissingBaselineError,
    NoSnapshotsError,
    Snapshot,
    SnapshotStore,
    SnapshotStoreError,
    SourceMismatchError,
)


class CountsPayload(TypedDict):
    changed: int
    added: int
    removed: int


class ChangePayload(TypedDict):
    change: str
    kind: str
    section: str
    heading: str
    before: str | None
    after: str | None


class PageDiffPayload(TypedDict):
    page_id: str
    title: str
    url: str
    before_captured_at: str
    before_unchanged_since: str
    after_captured_at: str
    counts: CountsPayload
    changes: list[ChangePayload]


class UncoveredPayload(TypedDict):
    page_id: str
    title: str
    reason: str


class DiffRunPayload(TypedDict):
    """The whole run as ``--format json`` emits it."""

    root_page_id: str
    requested_since: str
    requested_until: str | None
    effective_since: str
    nearest_used: bool
    counts: CountsPayload
    pages_covered: list[PageDiffPayload]
    pages_not_covered: list[UncoveredPayload]


@dataclass(frozen=True, slots=True)
class PageDiff:
    page_id: str
    title: str
    url: str
    before: Snapshot
    after: Snapshot
    changes: list[ChangedBlock]

    @property
    def changed(self) -> int:
        return sum(1 for change in self.changes if change.change == "changed")

    @property
    def added(self) -> int:
        return sum(1 for change in self.changes if change.change == "added")

    @property
    def removed(self) -> int:
        return sum(1 for change in self.changes if change.change == "removed")

    @property
    def counts(self) -> CountsPayload:
        return {"changed": self.changed, "added": self.added, "removed": self.removed}

    def as_dict(self) -> PageDiffPayload:
        return {
            "page_id": self.page_id,
            "title": self.title,
            "url": self.url,
            "before_captured_at": self.before.captured_at.isoformat(),
            "before_unchanged_since": self.before.unchanged_since.isoformat(),
            "after_captured_at": self.after.captured_at.isoformat(),
            "counts": self.counts,
            "changes": [_change_payload(change) for change in self.changes],
        }


def _change_payload(change: ChangedBlock) -> ChangePayload:
    return {
        "change": change.change,
        "kind": change.anchor.kind,
        "section": change.anchor.section,
        "heading": change.anchor.heading,
        "before": change.before.text if change.before else None,
        "after": change.after.text if change.after else None,
    }


def group_by_section(changes: list[ChangedBlock]) -> list[tuple[str, list[ChangedBlock]]]:
    """Consecutive changes sharing a section, so a renderer emits one heading per run."""
    grouped: list[tuple[str, list[ChangedBlock]]] = []
    for change in changes:
        if grouped and grouped[-1][0] == change.anchor.section:
            grouped[-1][1].append(change)
        else:
            grouped.append((change.anchor.section, [change]))
    return grouped


@dataclass(frozen=True, slots=True)
class UncoveredPage:
    """A page the run knows about but could not diff, and why."""

    page_id: str
    title: str
    reason: str

    def as_dict(self) -> UncoveredPayload:
        return {"page_id": self.page_id, "title": self.title, "reason": self.reason}


@dataclass(frozen=True, slots=True)
class DiffWindow:
    """The two ends of the comparison, and whether a late baseline is acceptable."""

    since: datetime
    until: datetime | None = None
    nearest: bool = False


@dataclass(frozen=True, slots=True)
class DiffRun:
    root_page_id: str
    window: DiffWindow
    effective_since: datetime
    pages: list[PageDiff]
    uncovered: list[UncoveredPage]

    @property
    def nearest_used(self) -> bool:
        return self.effective_since > self.window.since

    @property
    def changed(self) -> int:
        return sum(page.changed for page in self.pages)

    @property
    def added(self) -> int:
        return sum(page.added for page in self.pages)

    @property
    def removed(self) -> int:
        return sum(page.removed for page in self.pages)

    @property
    def title(self) -> str:
        return self.pages[0].title or self.root_page_id

    def as_dict(self) -> DiffRunPayload:
        return {
            "root_page_id": self.root_page_id,
            "requested_since": self.window.since.isoformat(),
            "requested_until": self.window.until.isoformat() if self.window.until else None,
            "effective_since": self.effective_since.isoformat(),
            "nearest_used": self.nearest_used,
            "counts": {"changed": self.changed, "added": self.added, "removed": self.removed},
            "pages_covered": [page.as_dict() for page in self.pages],
            "pages_not_covered": [page.as_dict() for page in self.uncovered],
        }


def build_diff_run(store: SnapshotStore, page_id: str, window: DiffWindow) -> DiffRun:
    """Compare every reachable page once, following links recorded at either end of the window."""
    uncovered: list[UncoveredPage] = []
    pages: list[PageDiff] = []
    seen: set[str] = set()
    pending = deque([page_id])
    while pending:
        current = pending.popleft()
        if current in seen:
            continue
        seen.add(current)
        sides: list[Snapshot] = []
        try:
            # extend keeps the observed endpoint when reading the other side raises.
            sides.extend(_window_sides(store, current, window))
            after, before = sides
            pages.append(_page_diff(current, before, after))
        except SnapshotStoreError as exc:
            if current == page_id:
                raise
            title = sides[0].observation.title if sides else ""
            uncovered.append(UncoveredPage(page_id=current, title=title, reason=str(exc)))
        pending.extend(_child_page_ids(sides))
    return DiffRun(
        root_page_id=page_id,
        window=window,
        effective_since=pages[0].before.captured_at,
        pages=pages,
        uncovered=uncovered,
    )


def _child_page_ids(sides: list[Snapshot]) -> list[str]:
    """Every recorded child at either selected endpoint, including when only one side exists."""
    return sorted({child for side in sides for child in side.observation.child_page_ids})


def _window_sides(store: SnapshotStore, page_id: str, window: DiffWindow) -> Iterator[Snapshot]:
    """Read the newer side first so it can establish coverage even if the baseline is missing."""
    observations = store.observations(page_id)
    if not observations:
        msg = f"no captures held for page {page_id} — run `notion snapshot {page_id}` first."
        raise NoSnapshotsError(msg)
    oldest = observations[0].captured_at
    yield _newer_side(store, page_id, until=window.until, oldest=oldest)
    yield _baseline(store, page_id, since=window.since, nearest=window.nearest, oldest=oldest)


def _page_diff(page_id: str, before: Snapshot, after: Snapshot) -> PageDiff:
    if before.source != after.source:
        msg = (
            f"page {page_id}: the baseline was captured by the {before.source!r} renderer and the "
            f"newer side by the {after.source!r} one. Their output differs everywhere, so a diff "
            "across them would report the renderer as change — capture a fresh baseline, or pick a "
            "window whose ends share a source."
        )
        raise SourceMismatchError(msg)
    return PageDiff(
        page_id=page_id,
        title=after.observation.title or before.observation.title,
        url=after.observation.url or before.observation.url,
        before=before,
        after=after,
        changes=diff_blocks(parse_blocks(before.body), parse_blocks(after.body)),
    )


def _newer_side(store: SnapshotStore, page_id: str, *, until: datetime | None, oldest: datetime) -> Snapshot:
    if until is None:
        return store.require_newest(page_id)
    bounded = store.newest_at_or_before(page_id, until)
    if bounded is None:
        msg = (
            f"no capture of page {page_id} at or before {until.isoformat()}; "
            f"the oldest capture held is {oldest.isoformat()}."
        )
        raise MissingBaselineError(msg)
    return bounded


def _baseline(store: SnapshotStore, page_id: str, *, since: datetime, nearest: bool, oldest: datetime) -> Snapshot:
    baseline = store.newest_at_or_before(page_id, since)
    if baseline is not None:
        return baseline
    if not nearest:
        msg = (
            f"no capture of page {page_id} predates {since.isoformat()}. The oldest capture held is "
            f"{oldest.isoformat()}, so this window has no baseline. Re-run with the nearest-capture "
            "fallback (--nearest on the CLI, nearest=true on the MCP tool) to diff from that oldest "
            "capture instead — the result then states it as the real cutoff."
        )
        raise MissingBaselineError(msg)
    return store.require_oldest(page_id)
