import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime

from django.db import transaction
from django.db.models import QuerySet
from django.utils import timezone

from teatree.core.backend_factory import iter_overlay_backends
from teatree.core.intake.forge_ingest_counting import count_ingest
from teatree.core.models import PullRequest, ReviewRequestPost, Ticket
from teatree.core.models.incoming_event import IncomingEvent
from teatree.loop.deciders import conflict_judges, review_intake_scanners, reviewed_head_judges
from teatree.loop.dispatch import dispatch
from teatree.loop.job_identity import Domain
from teatree.loop.persistence import persist_agent_actions
from teatree.loop.scanner_factories import _slack_broadcasts_scanner_for
from teatree.loop.scanners import event_handlers
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.event_handler_types import EventHandler, HandlingOutcome
from teatree.loop.scanners.event_reactions import wired
from teatree.loop.scanners.event_reactions.loops import SHIP_LOOP, wake
from teatree.loop.scanners.event_reactions.own_mr import FINISHED_PIPELINE_STATUSES
from teatree.loop.scanners.event_reactions.router import github_twins, reactions_for
from teatree.loop.scanners.event_reactions.subject import branch_run, request_subject
from teatree.loop.scanners.github_app_handlers import register_app_handlers
from teatree.loop.scanners.incoming_events import overlay_admits
from teatree.loop.scanners.mr_conflict import MrConflictJudge
from teatree.loop.scanners.reviewed_pr_head import ReviewedPrHeadJudge
from teatree.loop.scanners.reviewer_prs import ReviewerPrsScanner
from teatree.loop.scanners.slack_broadcasts import SlackBroadcastsScanner
from teatree.loops.enable_verdict import loop_admits
from teatree.utils.forge import PULL_REQUEST_PATHS

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Request:
    """The merge or pull request an event names, on its forge."""

    forge: str
    slug: str
    iid: int

    @property
    def path(self) -> str:
        return f"/{self.slug}/{PULL_REQUEST_PATHS[self.forge]}/{self.iid}"

    def open_and_ours(self) -> bool:
        return PullRequest.objects.own_live(slug=self.slug, pr_id=self.iid).exists()

    def approval_followed(self) -> bool:
        return PullRequest.objects.approval_followed().for_pr(slug=self.slug, pr_id=self.iid).exists()

    def reviewed_here(self) -> bool:
        return Ticket.objects.filter(role=Ticket.Role.REVIEWER, issue_url__iendswith=self.path).exists()

    def awaiting_review(self) -> bool:
        return ReviewRequestPost.objects.awaiting_review().filter(mr_url__iendswith=self.path).exists()


def _shipped_from_branch(event: IncomingEvent) -> Request | None:
    if (run := branch_run(event)) is None:
        return None
    row = PullRequest.objects.own_live_for_branch(slug=run.project, branch=run.branch)
    return Request(event.source, run.project, int(row.iid)) if row is not None and row.iid.isdecimal() else None


def _request(event: IncomingEvent) -> Request | None:
    # A GitHub check suite's thread is the suite, so the request a GitHub event names is read from its payload.
    if event.source == IncomingEvent.Source.GITHUB:
        if (subject := request_subject(event)) is not None:
            return Request(event.source, subject.project, subject.iid)
    elif event.thread_ref.isdecimal():
        return Request(event.source, event.channel_ref, int(event.thread_ref))
    return _shipped_from_branch(event)


@dataclass(frozen=True, slots=True)
class Reaction:
    """One poller family an event brings forward: its loop, and whether its poller reads this merge request."""

    family: str
    loop: str
    reads: Callable[[Request], bool]


OWN_STATE = Reaction("own state, conflicts and the sweep", SHIP_LOOP, Request.open_and_ours)
OWN_MERGE = Reaction("own merge decisions", Domain.FOLLOWUP.value, Request.open_and_ours)
APPROVALS = Reaction("approvals", Domain.INBOX.value, Request.approval_followed)
REVIEWER_HEADS = Reaction("reviewer new heads", Domain.REVIEW.value, Request.reviewed_here)
REVIEW_NAG = Reaction("review nag", Domain.FOLLOWUP.value, Request.awaiting_review)


def bring_forward(event: IncomingEvent, reactions: Iterable[Reaction]) -> list[ScanSignal]:
    """The pollers keep every decision: the event only runs the ones that read its merge request sooner."""
    if (request := _request(event)) is not None:
        for loop in dict.fromkeys(reaction.loop for reaction in reactions if reaction.reads(request)):
            wake(event, loop)
    return []


def bring_ship_tick_forward(event: IncomingEvent) -> list[ScanSignal]:
    return bring_forward(event, (OWN_STATE,))


wired.register_deciders(ReviewedPrHeadJudge, reviewed_head_judges)
wired.register_deciders(MrConflictJudge, conflict_judges)
wired.register_deciders(ReviewerPrsScanner, review_intake_scanners)


def broadcast_scanners() -> list[SlackBroadcastsScanner]:
    return [scanner for backend in iter_overlay_backends() if (scanner := _slack_broadcasts_scanner_for(backend))]


def recheck_approval_checks(slug: str, pr_id: int) -> None:
    """Each review-request message naming the MR is re-read from Slack and every MR on it from the forge."""
    for scanner in broadcast_scanners():
        scanner.recheck_messages_naming(slug, pr_id)


def follow_merge_request(event: IncomingEvent) -> list[ScanSignal]:
    if (subject := request_subject(event)) is not None:
        recheck_approval_checks(subject.project, subject.iid)
    return bring_forward(event, (OWN_STATE, OWN_MERGE, APPROVALS, REVIEWER_HEADS, REVIEW_NAG))


def note_pipeline_delivery(event: IncomingEvent) -> list[ScanSignal]:
    """A delivered pipeline stands the pipeline poll down; the poll's own replay is no evidence of delivery."""
    if (request := _request(event)) is not None and event.origin != IncomingEvent.Origin.POLL:
        PullRequest.objects.record_pipeline_delivery(slug=request.slug, pr_id=request.iid)
    return []


def follow_pipeline(event: IncomingEvent) -> list[ScanSignal]:
    note_pipeline_delivery(event)
    return bring_forward(event, (OWN_STATE, OWN_MERGE))


MERGE_REQUEST_CHANGED = EventHandler(
    source="gitlab",
    event_name="merge_request",
    actions=frozenset(
        {"open", "approved", "unapproved", "approval", "unapproval", "update", "merge", "close", "reopen"}
    ),
    loop=Domain.REVIEW.value,
    handle=follow_merge_request,
)


def _follow_note(event: IncomingEvent) -> list[ScanSignal]:
    return bring_ship_tick_forward(event)


NOTE_ADDED = EventHandler(source="gitlab", event_name="note", loop=SHIP_LOOP, handle=_follow_note)
PIPELINE_FINISHED = EventHandler(
    source="gitlab",
    event_name="pipeline",
    actions=FINISHED_PIPELINE_STATUSES,
    loop=SHIP_LOOP,
    handle=follow_pipeline,
)
PIPELINE_UNDER_WAY = EventHandler(
    source="gitlab",
    event_name="pipeline",
    actions=frozenset({"created", "pending", "running"}),
    loop=SHIP_LOOP,
    handle=note_pipeline_delivery,
)


def _register_with_github_twins(*handlers: EventHandler) -> None:
    for handler in handlers:
        for registered in (handler, *github_twins(handler)):
            event_handlers.HANDLERS.register(registered)


_register_with_github_twins(MERGE_REQUEST_CHANGED, NOTE_ADDED, PIPELINE_FINISHED, PIPELINE_UNDER_WAY)
register_app_handlers(event_handlers.HANDLERS)


def handle_incoming_event(event: IncomingEvent) -> HandlingOutcome:
    with transaction.atomic():
        now = timezone.now()
        if not _refresh_event(event, IncomingEvent.objects.unprocessed(now).select_for_update()):
            return HandlingOutcome.SKIPPED
        if not (reactions := reactions_for(event.source, event.event_name, event.action)):
            return HandlingOutcome.SKIPPED
        if aside := _aside(event):
            event.mark_processed(aside)
            return HandlingOutcome.SKIPPED
        owed = [reaction for reaction in reactions if reaction.name not in event.reacted]
        if not owed:
            event.mark_processed(IncomingEvent.Outcome.HANDLED)
            return HandlingOutcome.PROCESSED
        admitted = [reaction for reaction in owed if loop_admits(reaction.loop)]
        if not admitted:
            return HandlingOutcome.DEFERRED
        deadline = IncomingEvent.objects.claim_until(event.pk, now)
    return (
        HandlingOutcome.SKIPPED
        if deadline is None
        else _run_reactions(event, admitted, owed=len(owed), deadline=deadline)
    )


def _refresh_event(event: IncomingEvent, rows: QuerySet) -> bool:
    try:
        event.refresh_from_db(from_queryset=rows)
    except IncomingEvent.DoesNotExist:
        return False
    return True


def _run_reactions(
    event: IncomingEvent, admitted: list[EventHandler], *, owed: int, deadline: datetime
) -> HandlingOutcome:
    owned = IncomingEvent.objects.owned_for_handling(event.pk, deadline)
    for position, reaction in enumerate(admitted, start=1):
        error = _react(reaction, event, still_owned=owned.exists)
        with transaction.atomic():
            if not _refresh_event(event, owned.select_for_update()):
                return HandlingOutcome.SKIPPED
            if error:
                return _retry_or_dead_letter(event, error)
            if position == owed:
                event.mark_processed(IncomingEvent.Outcome.HANDLED)
                return HandlingOutcome.PROCESSED
            event.record_reaction(reaction.name)
    return HandlingOutcome.DEFERRED


def signal_unstored_event(event: IncomingEvent) -> None:
    """An event that is never stored runs its reactions once; one that fails is left to the poll it brings forward."""
    if not overlay_admits(event):
        return
    for reaction in reactions_for(event.source, event.event_name, event.action):
        if loop_admits(reaction.loop) and (error := _react(reaction, event, still_owned=_no_lease)):
            logger.warning("Unstored event %s: %s failed, %s", event.idempotency_key, reaction.name, error)


def _no_lease() -> bool:
    return True


def _react(handler: EventHandler, event: IncomingEvent, *, still_owned: Callable[[], bool]) -> str:
    """Run the handler and persist its signals; the error text, empty when it went through."""
    errors: dict[str, str] = {}
    try:
        signals = handler.handle(event)
        if signals and still_owned():
            actions = dispatch(signals, errors=errors)
            if actions and still_owned():
                persist_agent_actions(actions, errors=errors)
    except Exception as exc:
        logger.exception("Handler for incoming event %s raised", event.idempotency_key)
        return f"{type(exc).__name__}: {exc}"
    return "; ".join(f"{key}: {detail}" for key, detail in sorted(errors.items()))


def _aside(event: IncomingEvent) -> str:
    """The outcome of an event that needs no handling, empty when it is to be handled."""
    if not overlay_admits(event):
        return IncomingEvent.Outcome.NOT_ADMITTED
    from teatree.core.intake.supersession import stale_reason

    if (stale := stale_reason(event)) is not None:
        logger.info("Incoming event %s superseded: %s", event.idempotency_key, stale)
        count_ingest(f"{event.source}:superseded", may_flush=False)
        return IncomingEvent.Outcome.SUPERSEDED
    return ""


def _retry_or_dead_letter(event: IncomingEvent, error: str) -> HandlingOutcome:
    return HandlingOutcome.DEAD_LETTERED if event.record_failure(error) else HandlingOutcome.RETRY
