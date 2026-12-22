"""The start proposals the owner skipped, read and acted on through an overlay review hook.

Core holds no knowledge of how an overlay proposes or skips a start. An overlay that offers
``review.skipped_start_proposals`` (items with ``url``, ``title``, ``requester``,
``skipped_at``) and ``review.start_or_requeue_skipped(url, *, verb)`` (returning
``(done, detail)``) gets the section; with neither, the dashboard shows nothing.
"""

import datetime as dt
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Protocol, cast

from django.core.exceptions import ImproperlyConfigured

from teatree.core.overlay_loader import get_all_overlays
from teatree.dash.issue_link import issue_link

VERBS: tuple[str, ...] = ("start", "requeue")


class SkippedProposal(Protocol):
    url: str
    title: str
    requester: str
    skipped_at: dt.datetime


class SkippedStartHooks(Protocol):
    def skipped_start_proposals(self) -> Iterable[SkippedProposal]: ...

    def start_or_requeue_skipped(self, url: str, *, verb: str) -> tuple[bool, str]: ...


@dataclass(frozen=True, slots=True)
class SkippedRow:
    url: str
    href: str
    title: str
    requester: str
    skipped_at: dt.datetime


def _hooks() -> SkippedStartHooks | None:
    """The first overlay offering both hooks; ``None`` when none does."""
    try:
        overlays = list(get_all_overlays().values())
    except ImproperlyConfigured:
        return None
    offered = next((o for o in overlays if o.skipped_start_proposals and o.start_or_requeue_skipped), None)
    return cast("SkippedStartHooks", offered) if offered is not None else None


def skipped_rows() -> tuple[SkippedRow, ...] | None:
    """The skipped proposals newest first, or ``None`` when no overlay offers the hook."""
    hooks = _hooks()
    if hooks is None:
        return None
    return tuple(
        SkippedRow(
            url=item.url,
            href=issue_link(item.url)[0],
            title=item.title,
            requester=item.requester,
            skipped_at=item.skipped_at,
        )
        for item in hooks.skipped_start_proposals()
    )


def start_or_requeue(url: str, *, verb: str) -> tuple[bool, str]:
    """``(done, detail)`` from the overlay hook; refused, with nothing called, for an unknown verb or no hook."""
    if verb not in VERBS:
        return False, f"{verb!r} is not one of {', '.join(VERBS)}"
    hooks = _hooks()
    if hooks is None:
        return False, "no overlay offers skipped start proposals"
    return hooks.start_or_requeue_skipped(url, verb=verb)
