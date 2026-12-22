"""The rows of the snippets an instance declares as decision documents that name one ticket, for its decision sources.

Each snippet the ``decision_snippets`` setting lists is read with the factory's read identity, and only the lines that
name the ticket's merge requests or issue come back, never the whole page.
"""

import re
from collections.abc import Iterable
from typing import Protocol
from urllib.parse import quote

import httpx

from teatree.core.models import Ticket
from teatree.forge_client.forge_read import read_raw
from teatree.forge_identity.types import RefusalError

MAX_ROWS = 6
_ROW_ID = re.compile(r"\b[A-Z]{1,3}-[A-Z]?\d+\b")
_MERGE_REQUEST = re.compile(r"^https?://[^/]+/(?P<repo>.+?)/-/merge_requests/(?P<iid>\d+)")
_WHY = "read the decision rows that name this ticket"


class Snippet(Protocol):
    @property
    def project(self) -> str: ...
    @property
    def id(self) -> int: ...
    @property
    def label(self) -> str: ...


def needles_of(ticket: Ticket) -> tuple[str, ...]:
    """What names *ticket* in a row: its issue link and its merge requests (``!<iid>``, ``repo!<iid>``)."""
    urls = [ticket.issue_url, *ticket.pull_requests.values_list("url", flat=True)]  # ty: ignore[unresolved-attribute]
    found = [match for url in urls if (match := _MERGE_REQUEST.match(url))]
    merge_requests = [ref for match in found for ref in (f"!{match['iid']}", f"{match['repo']}!{match['iid']}")]
    return tuple(dict.fromkeys(needle for needle in (*(url for url in urls if url), *merge_requests) if needle))


def names(line: str, needle: str) -> bool:
    """Whether *line* names *needle* as a whole token: ``!12`` is not ``!123`` and not ``other/repo!12``."""
    return re.search(rf"(?<![\w/]){re.escape(needle)}(?![\w/])", line) is not None


def rows_naming(text: str, needles: Iterable[str]) -> list[tuple[str, str]]:
    """Each line of *text* that names a needle, as ``(its row id or its first words, the line without table bars)``."""
    named = tuple(needles)
    rows = []
    for line in text.splitlines():
        if any(names(line, needle) for needle in named):
            plain = " ".join(part.strip() for part in line.strip("| ").split("|") if part.strip())
            found = _ROW_ID.search(plain)
            row = found.group(0) if found else plain[:24]
            rows.append((row, plain.removeprefix(row).strip() if found else plain))
    return rows


def snippet_decisions(ticket: Ticket, snippets: Iterable[Snippet]) -> tuple[tuple[str, str], ...]:
    """``(source, row)`` per declared snippet row naming *ticket*; one line says so when a snippet cannot be read."""
    found: list[tuple[str, str]] = []
    needles = needles_of(ticket)
    for snippet in snippets:
        label = f"{snippet.label} {snippet.id}"
        path = f"projects/{quote(snippet.project, safe='')}/snippets/{snippet.id}/raw"
        try:
            text = read_raw(path, why=_WHY).decode("utf-8")
        except (RefusalError, ValueError, httpx.HTTPError) as error:
            found.append((label, f"could not be read ({type(error).__name__}), so its decisions are unknown"))
            continue
        rows = rows_naming(text, needles)
        found += [(f"{label}, row {row}", plain) for row, plain in rows[:MAX_ROWS]]
        if (more := len(rows) - MAX_ROWS) > 0:
            found.append((label, f"and {more} more rows name this ticket"))
    return tuple(found)
