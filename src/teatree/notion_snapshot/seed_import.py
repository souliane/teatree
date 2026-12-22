"""Seed the capture history from tool-result files left by the interactive connector.

Sessions that read a page through the claude.ai Notion connector leave the whole
rendered page on disk. Those files are real observations of the page at a real
moment, and throwing them away means a history that starts today. They are
recorded under the ``mcp`` source, because the connector's rendering differs from
the API renderer everywhere and the two must never be diffed against each other.
"""

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from teatree.backends.notion.errors import NotionError, normalize_object_id
from teatree.notion_snapshot.store import PendingCapture, SnapshotStore

#: Where the interactive harness parks one JSON file per tool result.
DEFAULT_SEARCH_ROOT = Path.home() / ".claude" / "projects"
CAPTURE_GLOB = "*/tool-results/*Notion-notion-fetch-*.txt"

_AS_OF = re.compile(r"\bas of (?P<stamp>\d{4}-\d{2}-\d{2}T[\d:.]+Z)")
_CONTENT = re.compile(r"<content>(?P<body>.*)</content>", re.DOTALL)


@dataclass(frozen=True, slots=True)
class ToolResultCapture:
    path: Path
    page_id: str
    title: str
    url: str
    body: str
    captured_at: datetime


@dataclass(frozen=True, slots=True)
class ImportSummary:
    scanned: int
    matched: int
    recorded: int
    bodies_written: int

    def as_dict(self) -> dict[str, int]:
        return {
            "scanned": self.scanned,
            "matched": self.matched,
            "recorded": self.recorded,
            "bodies_written": self.bodies_written,
        }


def read_tool_result(path: Path) -> ToolResultCapture | None:
    """Parse one tool-result file, or return ``None`` when it is not a page fetch."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    text = str(payload.get("text", ""))
    url = str(payload.get("url", ""))
    body = _CONTENT.search(text)
    stamp = _AS_OF.search(text)
    if body is None or stamp is None or not url:
        return None
    try:
        page_id = normalize_object_id(url)
    except NotionError:
        return None
    return ToolResultCapture(
        path=path,
        page_id=page_id,
        title=str(payload.get("title", "")),
        url=url,
        body=body.group("body"),
        captured_at=datetime.fromisoformat(stamp.group("stamp")).astimezone(UTC),
    )


def import_tool_results(store: SnapshotStore, *, page_id: str, search_root: Path) -> ImportSummary:
    """Record every capture of *page_id* found under *search_root*, oldest first."""
    candidates = sorted(search_root.glob(CAPTURE_GLOB))
    parsed = [read_tool_result(path) for path in candidates]
    matched = sorted(
        (capture for capture in parsed if capture is not None and capture.page_id == page_id),
        key=lambda capture: capture.captured_at,
    )
    bodies_written = 0
    recorded = 0
    for capture in matched:
        outcome = store.record(
            PendingCapture(
                page_id=page_id,
                body=capture.body,
                title=capture.title,
                url=capture.url,
                source="mcp",
                captured_at=capture.captured_at,
            )
        )
        recorded += int(outcome.observation_was_new)
        bodies_written += int(outcome.body_was_new)
    return ImportSummary(
        scanned=len(candidates), matched=len(matched), recorded=recorded, bodies_written=bodies_written
    )
