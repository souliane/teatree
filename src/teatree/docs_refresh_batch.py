import hashlib
import json
import re
from pathlib import Path
from typing import TYPE_CHECKING, TypedDict, cast

from teatree.quality.docs_map import repository_git, safe_path
from teatree.quality.docs_scope import MAX_REFRESH_PAGES, selection_from_batch, writable_refresh_page
from teatree.utils.git_remote import slug_from_remote

if TYPE_CHECKING:
    from collections.abc import Sequence

    from teatree.quality.docs_history import StalePage


class DocsRefreshMapEntry(TypedDict):
    path: str
    title: str
    summary: str
    covers: list[str]
    generated: list[str]
    reviewed_at: str


class DocsRefreshPage(TypedDict):
    path: str
    map_entry: DocsRefreshMapEntry
    reviewed_at: str


class DocsRefreshBatch(TypedDict):
    version: int
    batch_id: str
    repository: str
    main_sha: str
    pages: list[DocsRefreshPage]


_SHA = re.compile(r"[0-9a-f]{40}")
_SLUG = re.compile(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+")
_BATCH_KEYS = frozenset({"version", "batch_id", "repository", "main_sha", "pages"})
_ENTRY_KEYS = frozenset({"path", "title", "summary", "covers", "generated", "reviewed_at"})


def _identity(batch: DocsRefreshBatch) -> str:
    payload = {key: value for key, value in batch.items() if key != "batch_id"}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:24]


def validate_batch(raw: object) -> DocsRefreshBatch:
    selected, _base = selection_from_batch(raw)
    if not isinstance(raw, dict) or raw.keys() != _BATCH_KEYS or type(raw["version"]) is not int:
        message = "invalid documentation batch fields"
        raise ValueError(message)
    if not isinstance(raw["repository"], str) or _SLUG.fullmatch(raw["repository"]) is None:
        message = "invalid documentation batch repository"
        raise ValueError(message)
    if raw["batch_id"] != _identity(cast("DocsRefreshBatch", raw)):
        message = "documentation batch identity does not match its frozen input"
        raise ValueError(message)
    for selected_path, page in zip(selected, raw["pages"], strict=True):
        _validate_page(page, selected_path)
    return cast("DocsRefreshBatch", raw)


def _validate_page(page: object, selected_path: str) -> None:
    if not isinstance(page, dict) or page.keys() != {"path", "map_entry", "reviewed_at"}:
        message = "invalid documentation batch page"
        raise ValueError(message)
    entry = page["map_entry"]
    if not isinstance(entry, dict) or entry.keys() != _ENTRY_KEYS or entry.get("path") != selected_path:
        message = "invalid frozen documentation map entry"
        raise ValueError(message)
    if any(not isinstance(entry[key], str) for key in ("path", "title", "summary", "reviewed_at")):
        message = "invalid frozen documentation map text"
        raise ValueError(message)
    if any(not safe_path(pattern) for pattern in entry.get("covers", []) if isinstance(pattern, str)):
        message = "unsafe frozen documentation source glob"
        raise ValueError(message)
    for key in ("covers", "generated"):
        if not isinstance(entry[key], list) or any(not isinstance(value, str) or not value for value in entry[key]):
            message = "invalid frozen documentation map list"
            raise ValueError(message)
    if page["reviewed_at"] != entry["reviewed_at"] or (
        entry["reviewed_at"] not in {"introduced", "unreviewed"} and _SHA.fullmatch(entry["reviewed_at"]) is None
    ):
        message = "invalid documentation batch review base"
        raise ValueError(message)


def build_batch(root: Path, stale: "Sequence[StalePage]", *, max_pages: int = 5) -> DocsRefreshBatch:
    if type(max_pages) is not int or not 1 <= max_pages <= MAX_REFRESH_PAGES:
        message = "documentation batch must select at most five pages"
        raise ValueError(message)
    pages: list[DocsRefreshPage] = []
    eligible = (row for row in stale if writable_refresh_page(row.page.path))
    for item in sorted(eligible, key=lambda row: (-row.changed_lines, row.page.path))[:max_pages]:
        entry: DocsRefreshMapEntry = {
            "path": item.page.path,
            "title": item.page.title,
            "summary": item.page.summary,
            "covers": list(item.page.covers),
            "generated": list(item.page.generated),
            "reviewed_at": item.page.reviewed_at,
        }
        pages.append({"path": item.page.path, "map_entry": entry, "reviewed_at": item.page.reviewed_at})
    raw: DocsRefreshBatch = {
        "batch_id": "",
        "version": 1,
        "repository": slug_from_remote(repository_git(root, "remote", "get-url", "origin").strip()),
        "main_sha": repository_git(root, "rev-parse", "--verify", "origin/main^{commit}").strip(),
        "pages": pages,
    }
    raw["batch_id"] = _identity(raw)
    return validate_batch(raw)
