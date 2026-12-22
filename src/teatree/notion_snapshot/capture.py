"""Read one page's own body, and the ids of the sub-pages inside it.

The renderer normally inlines a child page's blocks into its parent. That is
wrong for a capture history: a sub-page edit would then read as a parent edit,
and the sub-page would have no history of its own. So the walk stops at every
``child_page`` block and records its id instead — one snapshot per page, and
``--recurse`` visits them explicitly.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol, TypedDict, cast

from teatree.backends.notion.errors import NotionError
from teatree.backends.notion.liveness import LivenessVerdict
from teatree.backends.notion.markdown import BlockMarkdownRenderer, rich_text_plain
from teatree.notion_snapshot.store import (
    PendingCapture,
    RecordOutcome,
    SnapshotStore,
    SnapshotStoreError,
    require_page_id,
)
from teatree.types import RawAPIDict


class CapturedPagePayload(TypedDict):
    page_id: str
    title: str
    captured_at: str
    content_sha256: str
    body_was_new: bool


class SkippedPagePayload(TypedDict):
    page_id: str
    title: str
    reason: str


class CaptureRunPayload(TypedDict):
    """One capture run, as every surface reports it."""

    captured: list[CapturedPagePayload]
    skipped: list[SkippedPagePayload]


class NotionCaptureReader(Protocol):
    """The three reads a capture needs, declared structurally so a test can stand in."""

    def get_page(self, page_id: str) -> RawAPIDict: ...  # pragma: no branch

    def list_block_children(self, block_id: str) -> list[RawAPIDict]: ...  # pragma: no branch

    def page_liveness(self, page_id: str) -> LivenessVerdict: ...  # pragma: no branch


@dataclass(frozen=True, slots=True)
class CapturedPage:
    page_id: str
    title: str
    url: str
    body: str
    child_pages: dict[str, str]


@dataclass(frozen=True, slots=True)
class SkippedPage:
    page_id: str
    title: str
    reason: str


@dataclass(frozen=True, slots=True)
class CaptureRun:
    recorded: list[RecordOutcome]
    skipped: list[SkippedPage]

    def as_dict(self) -> CaptureRunPayload:
        return {
            "captured": [
                {
                    "page_id": outcome.page_id,
                    "title": outcome.observation.title,
                    "captured_at": outcome.observation.captured_at.isoformat(),
                    "content_sha256": outcome.observation.content_sha256,
                    "body_was_new": outcome.body_was_new,
                }
                for outcome in self.recorded
            ],
            "skipped": [{"page_id": page.page_id, "title": page.title, "reason": page.reason} for page in self.skipped],
        }


class PageCapture:
    def __init__(self, client: NotionCaptureReader) -> None:
        self._client = client

    def capture(self, page_id: str) -> CapturedPage:
        """Render *page_id*'s own body; raise when the page is not provably live."""
        verdict = self._client.page_liveness(page_id)
        if not verdict.readable:
            raise verdict.as_error(page_id)
        child_pages: dict[str, str] = {}

        def children_of(block_id: str) -> list[RawAPIDict]:
            if block_id in child_pages:
                return []
            blocks = self._client.list_block_children(block_id)
            child_pages.update(
                {str(block.get("id", "")): _child_page_title(block) for block in blocks if _is_child_page(block)}
            )
            return blocks

        top_level = children_of(page_id)
        body = BlockMarkdownRenderer(children_of).render(top_level)
        page = self._client.get_page(page_id)
        return CapturedPage(
            page_id=page_id,
            title=page_title(page),
            url=str(page.get("url", "")),
            body=body,
            child_pages=child_pages,
        )


def capture_tree(
    capture: PageCapture,
    store: SnapshotStore,
    page_id: str,
    *,
    recurse: bool,
    captured_at: datetime,
) -> CaptureRun:
    """Capture *page_id*, then each sub-page it contains when *recurse*.

    A sub-page that cannot be read is reported, never dropped: the whole point of
    ``--recurse`` is knowing which pages the answer actually covers.
    """
    root = capture.capture(page_id)
    recorded = [_record(store, root, captured_at)]
    skipped: list[SkippedPage] = []
    if not recurse:
        return CaptureRun(recorded=recorded, skipped=skipped)
    visited = {page_id}
    pending = {child: title for child, title in root.child_pages.items() if child not in visited}
    while pending:
        child_id, child_title = pending.popitem()
        visited.add(child_id)
        try:
            child = capture.capture(require_page_id(child_id))
            recorded.append(_record(store, child, captured_at))
        except (NotionError, SnapshotStoreError) as exc:
            skipped.append(SkippedPage(page_id=child_id, title=child_title, reason=str(exc).splitlines()[0]))
            continue
        pending.update({new: title for new, title in child.child_pages.items() if new not in visited})
    return CaptureRun(recorded=recorded, skipped=skipped)


def _record(store: SnapshotStore, page: CapturedPage, captured_at: datetime) -> RecordOutcome:
    return store.record(
        PendingCapture(
            page_id=page.page_id,
            body=page.body,
            title=page.title,
            url=page.url,
            source="api",
            captured_at=captured_at,
            child_page_ids=tuple(sorted(page.child_pages)),
        )
    )


def page_title(page: RawAPIDict) -> str:
    """The page's own title, wherever the workspace put the title property."""
    properties = page.get("properties")
    if not isinstance(properties, dict):
        return ""
    for value in cast("RawAPIDict", properties).values():
        if isinstance(value, dict) and cast("RawAPIDict", value).get("type") == "title":
            title = cast("RawAPIDict", value).get("title")
            if isinstance(title, list):
                return rich_text_plain(cast("list[RawAPIDict]", title))
    return ""


def _is_child_page(block: RawAPIDict) -> bool:
    return block.get("type") == "child_page"


def _child_page_title(block: RawAPIDict) -> str:
    payload = block.get("child_page")
    return str(cast("RawAPIDict", payload).get("title", "")) if isinstance(payload, dict) else ""
