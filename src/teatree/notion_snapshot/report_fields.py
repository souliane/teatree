"""Requested dates shown alongside the actual captures in human-readable reports."""

from teatree.notion_snapshot.report import DiffWindow


def requested_bounds(window: DiffWindow) -> list[tuple[str, str]]:
    rows = [("Requested since", window.since.isoformat())]
    if window.until is not None:
        rows.append(("Requested until", window.until.isoformat()))
    return rows
