"""Decisions about a merge request we authored: findings, notes, conflicts, triage, self-review, re-request."""

from typing import TYPE_CHECKING

from teatree.core.models import PullRequest
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.event_handler_types import EventHandler
from teatree.loop.scanners.event_reactions.loops import SHIP_LOOP, wake
from teatree.loop.scanners.event_reactions.subject import request_subject
from teatree.loop.scanners.event_reactions.wired import deciders
from teatree.loop.scanners.mr_conflict import UNKNOWN_KIND, MrConflictJudge

if TYPE_CHECKING:
    from teatree.core.models.incoming_event import IncomingEvent
    from teatree.types import RawAPIDict

FINISHED_PIPELINE_STATUSES = frozenset({"success", "failed", "canceled"})


class MergeStateUnreadError(Exception):
    """The forge has not computed a mergeability yet, so the event retries rather than judge the request clean."""


def decide_conflicts(event: "IncomingEvent") -> list[ScanSignal]:
    """A push or an update moves a target branch under a merge request of ours; each is judged as the sweep does."""
    if (ref := request_subject(event)) is not None:
        rows = PullRequest.objects.own_live(slug=ref.project, pr_id=ref.iid)
        pr: RawAPIDict = {"title": ref.title, "sha": ref.head_sha}
    else:
        rows = PullRequest.objects.live().filter(repo__iexact=event.channel_ref, ticket__role="author")
        pr = {}
    scanners = deciders(MrConflictJudge)
    judged = (scanner.judge(row.url, {**pr, "web_url": row.url}) for row in rows for scanner in scanners)
    signals = [signal for signal in judged if signal is not None]
    if any(signal.kind == UNKNOWN_KIND for signal in signals):
        msg = "a merge state the forge had not computed yet; no poll follows an event, so it is read again"
        raise MergeStateUnreadError(msg)
    return signals


def list_a_new_merge_request(event: "IncomingEvent") -> list[ScanSignal]:
    """A merge request that opens is listed at once instead of at the next poll; the poll decides whose it is."""
    wake(event, SHIP_LOOP)
    return []


PUSH_MOVED = EventHandler(source="gitlab", event_name="push", loop=SHIP_LOOP, handle=decide_conflicts)
MERGE_REQUEST_MOVED = EventHandler(
    source="gitlab",
    event_name="merge_request",
    actions=frozenset({"update", "reopen"}),
    loop=SHIP_LOOP,
    handle=decide_conflicts,
)
MERGE_REQUEST_OPENED = EventHandler(
    source="gitlab",
    event_name="merge_request",
    actions=frozenset({"open"}),
    loop=SHIP_LOOP,
    handle=list_a_new_merge_request,
)

REACTIONS: tuple[EventHandler, ...] = (PUSH_MOVED, MERGE_REQUEST_MOVED, MERGE_REQUEST_OPENED)
