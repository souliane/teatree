"""Decisions about a merge request we review: a new head, an unreviewed request, a dismissed approval."""

from typing import TYPE_CHECKING

from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.event_handler_types import EventHandler
from teatree.loop.scanners.event_reactions.loops import REVIEW_LOOP
from teatree.loop.scanners.event_reactions.subject import request_subject
from teatree.loop.scanners.event_reactions.wired import deciders
from teatree.loop.scanners.reviewed_pr_head import ReviewedPrHeadJudge
from teatree.loop.scanners.reviewer_prs import ReviewerPrsScanner

if TYPE_CHECKING:
    from teatree.core.models.incoming_event import IncomingEvent


def reopen_review_on_a_moved_head(event: "IncomingEvent") -> list[ScanSignal]:
    """A moved head of a merge request the factory took a review on is judged as the poll judges it, a held one too.

    An unreadable head or reviewer list raises, so the event is read again.
    """
    if (ref := request_subject(event)) is None or not (url := ref.url):
        return []
    judged = (
        scanner.judge(ticket, recheck_held=True)
        for scanner in deciders(ReviewedPrHeadJudge)
        for ticket in scanner.watched(url)
    )
    return [signal for signal in judged if signal is not None]


def take_a_merge_request_into_review(event: "IncomingEvent") -> list[ScanSignal]:
    """A merge request of a repository reviewed unasked that opens, reopens or updates is reviewed as the poll does."""
    if (ref := request_subject(event)) is None or not (url := ref.url):
        return []
    signals: list[ScanSignal] = []
    for scanner in deciders(ReviewerPrsScanner):
        if not scanner.reviews_unrequested(ref.project) or (pr := scanner.open_unrequested(ref.project, url)) is None:
            continue
        signals.extend(scanner.delivered_signals(pr))
    return signals


REVIEWED_HEAD_MOVED = EventHandler(
    source="gitlab",
    event_name="merge_request",
    actions=frozenset({"update", "reopen"}),
    loop=REVIEW_LOOP,
    handle=reopen_review_on_a_moved_head,
)

REVIEW_INTAKE = EventHandler(
    source="gitlab",
    event_name="merge_request",
    actions=frozenset({"open", "reopen", "update"}),
    loop=REVIEW_LOOP,
    handle=take_a_merge_request_into_review,
)

REACTIONS: tuple[EventHandler, ...] = (REVIEWED_HEAD_MOVED, REVIEW_INTAKE)
