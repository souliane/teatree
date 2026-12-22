"""Read an own-MR's CI verdict the list payload never carried, bounded and memoised.

A cross-project MR list (``/merge_requests?scope=created_by_me``) carries no
``head_pipeline``, no ``status_check_rollup`` and no ``mergeable_state``, so every
MR in it resolves to the empty status — which
:mod:`teatree.loop.scanners.my_prs` reads as legitimately-in-progress. The red-MR
lane is therefore structurally unreachable on that payload, however red the MR is.
This module fills that gap per MR.

The read routes through :meth:`CodeHostQuery.required_checks_status`, which applies the
head pipeline verdict to the pipeline entries ``fetch_required_checks_rollup`` returns.

It is a merge-gate read, so it fails CLOSED on a genuine red. It does NOT fail
closed on an UNREADABLE one: ``required_checks_status`` reports a rollup it could
not read as ``"unreadable"``, and this module maps that to the empty status — the
same "nobody looked yet" reading an unread MR gets. A forge hiccup is not a broken
PR, and routing one to the debug agent spends an agent on a pipeline nobody has
seen. A genuinely red MR still reports ``"failed"`` and is still dispatched.

A tick shares one bounded set of reads across its scanners. A later tick needs a
new observation because a replacement pipeline can test the same commit. The
least recently read heads are prioritised, so a backlog larger than the budget
rotates through the forge.
"""

import itertools
import logging
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from teatree.loop.scanners.own_mr_pipeline import STATUS_BY_VERDICT
from teatree.loop.scanners.scan_deadline import current_scan_deadline
from teatree.utils.url_slug import pr_ref_from_url

logger = logging.getLogger(__name__)

type Head = tuple[str, str]

# The floor: an author with six or fewer open MRs keeps the six-read budget.
DEFAULT_MAX_PER_TICK = 6

# 12 reads at the slowest measured 2.68 s take 32 s of the 60 s scan deadline.
MAX_READS_PER_TICK = 12

_HISTORY_CAPACITY = 512
_LAST_READ: dict[Head, int] = {}
_PENDING_READ_AT: dict[Head, datetime] = {}
_READ_SEQUENCE = itertools.count(1)


def reset_ci_memo() -> None:
    _LAST_READ.clear()
    _PENDING_READ_AT.clear()


def _remember[V](table: dict[Head, V], head: Head, value: V) -> None:
    if len(table) >= _HISTORY_CAPACITY:
        table.clear()
    table[head] = value


def _seconds_until_scan_deadline() -> float:
    deadline = current_scan_deadline()
    return -1 if deadline is None else max(0.0, deadline - time.monotonic())


def _required_checks_status(url: str, head_sha: str) -> str:
    """The merge gate's verdict for the observed head of the MR at *url*."""
    from teatree.core.merge.ci_rollup import CodeHostQuery

    ref = pr_ref_from_url(url)
    if ref is None:
        return ""
    return CodeHostQuery.for_ref(ref).required_checks_status(head_sha=head_sha)


def _pipeline_poll_stands_down(url: str, last_read: datetime) -> bool:
    from teatree.core.models.pull_request import PullRequest

    ref = pr_ref_from_url(url)
    return ref is not None and PullRequest.objects.pipeline_poll_stands_down(
        slug=ref.slug, pr_id=ref.pr_id, last_read=last_read
    )


@dataclass(slots=True)
class BoundedCiEnricher:
    """Shares a bounded pipeline observation per head within one tick."""

    resolve: Callable[[str], str] | None = None
    stands_down: Callable[[str, datetime], bool] = field(default=_pipeline_poll_stands_down)
    max_per_tick: int = MAX_READS_PER_TICK
    _open_heads: dict[Head, None] = field(default_factory=dict, init=False, repr=False)
    _observed: dict[Head, str] = field(default_factory=dict, init=False, repr=False)
    _stood_down: set[Head] = field(default_factory=set, init=False, repr=False)
    _read_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    @property
    def read_budget(self) -> int:
        return min(MAX_READS_PER_TICK, self.max_per_tick, max(DEFAULT_MAX_PER_TICK, len(self._open_heads)))

    def observe_open_prs(self, heads: Iterable[Head]) -> None:
        """Count the readable ``(url, head_sha)`` pairs a scanner will ask about; a shared pair counts once."""
        self._open_heads.update(dict.fromkeys(head for head in heads if all(head)))

    def status_for(self, *, url: str, head_sha: str) -> str:
        """The MR's pipeline status, or ``""`` when it was not read this tick.

        Both identifiers are required: without a URL there is nothing to query, and
        without a head SHA there is no key that a later push would invalidate — a
        verdict memoised against a moving target is worse than no verdict. Reads are
        serialised so a head two scanners want is read once, and a scanner still
        waiting at the scan deadline gets the empty status.
        """
        if not url or not head_sha:
            return ""
        head = (url, head_sha)
        if not self._read_lock.acquire(timeout=_seconds_until_scan_deadline()):
            return ""
        try:
            return self._resolve_under_lock(head)
        finally:
            self._read_lock.release()

    def _resolve_under_lock(self, head: Head) -> str:
        if head in self._observed:
            return self._observed[head]
        if self._stands_down(head):
            self._stood_down.add(head)
            return "pending"
        self._stood_down.discard(head)
        self._open_heads.setdefault(head)
        if head not in self._next_reads():
            return ""
        status = STATUS_BY_VERDICT.get(self._read(head), "")
        self._observed[head] = status
        _remember(_LAST_READ, head, next(_READ_SEQUENCE))
        if status == "pending":
            _remember(_PENDING_READ_AT, head, datetime.now(UTC))
        else:
            _PENDING_READ_AT.pop(head, None)
        return status

    def _stands_down(self, head: Head) -> bool:
        last_read = _PENDING_READ_AT.get(head)
        if last_read is None:
            return False
        try:
            return self.stands_down(head[0], last_read)
        except Exception as exc:  # noqa: BLE001 — unreadable evidence means the poll runs.
            logger.warning("my_prs_ci: delivery evidence unreadable for %s: %s", head[0], exc)
            return False

    def _next_reads(self) -> list[Head]:
        pending = [
            head for head in tuple(self._open_heads) if head not in self._observed and head not in self._stood_down
        ]
        pending.sort(key=lambda head: _LAST_READ.get(head, 0))
        return pending[: max(0, self.read_budget - len(self._observed))]

    def _read(self, head: Head) -> str:
        url, sha = head
        try:
            return _required_checks_status(url, sha) if self.resolve is None else self.resolve(url)
        except Exception as exc:  # noqa: BLE001 — a forge read must never crash a tick.
            logger.warning("my_prs_ci: CI read failed for %s: %s", url, exc)
            return ""


__all__ = ["DEFAULT_MAX_PER_TICK", "MAX_READS_PER_TICK", "BoundedCiEnricher", "reset_ci_memo"]
