"""Slack cursor-pagination helper shared across the ``backends.slack`` reads.

Slack's ``conversations.*`` / ``users.*`` reads return at most one page and
carry the next page's cursor in ``response_metadata.next_cursor``. This is the
single source of truth for extracting that cursor so every read in the package
walks pages the same way.
"""

import logging
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import cast

from teatree.backends.slack.bot_errors import SlackReadRefusedError
from teatree.types import RawAPIDict


def next_cursor(data: RawAPIDict, *, strict: bool = False) -> str | None:
    """Read the next cursor. A strict reader must distinguish malformed metadata from the last page."""
    meta = data.get("response_metadata", {})
    cursor = meta.get("next_cursor") if isinstance(meta, dict) else None
    if strict and (not isinstance(meta, dict) or (cursor is not None and not isinstance(cursor, str))):
        msg = "malformed_cursor"
        raise ValueError(msg)
    if isinstance(cursor, str) and cursor.strip():
        return cursor
    if strict and data.get("has_more"):
        msg = "missing_cursor"
        raise ValueError(msg)
    return None


type PageGetter = Callable[[str, dict[str, str | int]], RawAPIDict]


@dataclass(frozen=True, slots=True)
class PageLimit:
    cap: int
    subject: str
    items_key: str = "messages"
    message_limit: int | None = None


def page_rows(data: RawAPIDict, key: str = "messages") -> list[RawAPIDict]:
    items = data.get(key)
    return [cast("RawAPIDict", row) for row in items if isinstance(row, dict)] if isinstance(items, list) else []


def _items(
    get: PageGetter, method: str, params: dict[str, str | int], limit: PageLimit, *, strict: bool
) -> Iterator[RawAPIDict]:
    page = dict(params)
    for _ in range(limit.cap):
        data = get(method, page.copy())
        if not data.get("ok"):
            raise SlackReadRefusedError(method, limit.subject, str(data.get("error") or "unknown_error"))
        raw = data.get(limit.items_key)
        rows = page_rows(data, limit.items_key)
        if strict and limit.items_key == "messages" and (not isinstance(raw, list) or len(raw) != len(rows)):
            raise SlackReadRefusedError(method, limit.subject, "malformed_page")
        yield from rows
        try:
            cursor = next_cursor(data, strict=strict)
        except ValueError as exc:
            raise SlackReadRefusedError(method, limit.subject, str(exc)) from exc
        if not cursor:
            return
        page["cursor"] = cursor
    if strict:
        raise SlackReadRefusedError(method, limit.subject, "page_cap_reached")
    logging.getLogger(__name__).warning(
        "Slack %s hit the %d-page cap on %s; the read is truncated", method, limit.cap, limit.subject
    )


def walk_pages(
    get: PageGetter, method: str, params: dict[str, str | int], *, limit: PageLimit, strict: bool = False
) -> list[RawAPIDict]:
    """Collect complete pages or stop as soon as the requested number of distinct messages is present."""
    rows = _items(get, method, params, limit, strict=strict)
    if limit.message_limit is None:
        return list(rows)
    messages: dict[str, RawAPIDict] = {}
    for row in rows:
        ts = row.get("ts")
        if not isinstance(ts, str) or not ts:
            raise SlackReadRefusedError(method, limit.subject, "missing_message_timestamp")
        messages.setdefault(ts, row)
        if len(messages) == limit.message_limit:
            break
    return list(messages.values())
