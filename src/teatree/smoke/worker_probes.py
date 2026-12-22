"""Checks the worker runs after a smoke run merged, each from what the factory itself recorded: nothing new is sent."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final

from django.db.models import QuerySet, Sum
from django.utils import timezone

from teatree.core.models import ForgeIngestCounter, PendingChatInjection, PullRequest, Ticket
from teatree.core.models.incoming_event import IncomingEvent
from teatree.core.models.loop import Loop
from teatree.core.models.transition import TicketTransition
from teatree.core.retention.owner_registry import configured_slack_owner_ids
from teatree.loop.incoming_event_handling import MERGE_REQUEST_CHANGED, NOTE_ADDED, PIPELINE_FINISHED
from teatree.loop.scanners.event_handler_types import EventHandler
from teatree.loop.scanners.event_reactions.loops import SHIP_LOOP, wake_kind
from teatree.smoke.slack_user_read import read_named_message
from teatree.smoke.smoke_blockers import fix_for
from teatree.smoke.smoke_rubric import BLOCKED, FAILED, NOT_TESTABLE, WORKED, ProbeResult
from teatree.utils.url_slug import pr_ref_from_url

WAITING_GRACE = timedelta(seconds=120)
_COUNTER_SLACK = timedelta(minutes=2)
_NO_ROUTE_FIX = fix_for("event-route-missing")
_HANDLERS = (MERGE_REQUEST_CHANGED, NOTE_ADDED, PIPELINE_FINISHED)
SMOKE_RUN_KEY: Final = "smoke_run"

type WorkerProbe = Callable[[RunContext], ProbeResult]


def smoke_runs(overlay: str) -> QuerySet[Ticket]:
    return Ticket.objects.filter(overlay=overlay, extra__has_key=SMOKE_RUN_KEY)


@dataclass(frozen=True, slots=True)
class RunContext:
    """What a worker check may read: the run's ticket and the places the ticket names."""

    ticket: Ticket
    places: Mapping[str, str]

    @property
    def merge_request(self) -> PullRequest | None:
        return PullRequest.objects.filter(ticket=self.ticket).order_by("-pk").first()

    @property
    def previous_run(self) -> Ticket | None:
        merged = smoke_runs(self.ticket.overlay).filter(state__in=Ticket.merged_states(), pk__lt=self.ticket.pk)
        return merged.order_by("-pk").first()

    def _moved_to(self, state: str) -> datetime | None:
        moves = TicketTransition.objects.filter(ticket=self.ticket, to_state=state).order_by("created_at")
        return moves.values_list("created_at", flat=True).first()

    @property
    def open_until_merged(self) -> tuple[datetime, datetime]:
        """The minutes a wake for this run can have been counted in, with the counter's own slack on both sides."""
        opened = self._moved_to(Ticket.State.PR_OPENED) or timezone.now()
        merged = self._moved_to(Ticket.State.MERGED) or timezone.now()
        return opened - _COUNTER_SLACK, merged + _COUNTER_SLACK


def _wakes(context: RunContext, handlers: tuple[EventHandler, ...]) -> tuple[int, datetime | None]:
    start, end = context.open_until_merged
    counted = ForgeIngestCounter.objects.filter(
        kind__in=[wake_kind(handler.source, SHIP_LOOP, handler.event_name) for handler in handlers],
        window_start__range=(start, end),
    )
    return counted.aggregate(total=Sum("count"))["total"] or 0, counted.order_by("-window_start").values_list(
        "window_start", flat=True
    ).first()


def event_effect(handler: EventHandler) -> WorkerProbe:
    """The probe of one event kind: it was acted on at once (a wake was counted) and none is left waiting."""

    def probe(context: RunContext) -> ProbeResult:
        merge_request = context.merge_request
        ref = pr_ref_from_url(merge_request.url) if merge_request is not None else None
        if ref is None:
            return ProbeResult(BLOCKED, "the run has no merge request to read events for", "Open the merge request.")
        stored = IncomingEvent.objects.filter(
            source=handler.source,
            event_name=handler.event_name,
            channel_ref__iexact=ref.slug,
            thread_ref=str(ref.pr_id),
        )
        waiting = stored.filter(processed_at__isnull=True, received_at__lte=timezone.now() - WAITING_GRACE).count()
        woken, _last = _wakes(context, (handler,))
        counts = f"{woken} wakes counted, {stored.count()} events stored, {waiting} waiting"
        if waiting:
            return ProbeResult(FAILED, f"event not handled: {counts}", "Read why the event handler did not run.")
        if woken:
            return ProbeResult(WORKED, counts)
        if stored.exists():
            return ProbeResult(FAILED, f"event did not wake the ship loop: {counts}", "Read the event handler's log.")
        return ProbeResult(BLOCKED, f"no {handler.event_name} event reached the factory: {counts}", _NO_ROUTE_FIX)

    return probe


def ship_ran_after_the_last_wake(context: RunContext) -> ProbeResult:
    woken, last = _wakes(context, _HANDLERS)
    if last is None:
        return ProbeResult(NOT_TESTABLE, "no event of this run woke the ship loop: 0 wakes counted", _NO_ROUTE_FIX)
    ran = Loop.objects.filter(name=SHIP_LOOP).values_list("last_run_at", flat=True).first()
    if ran is None or ran < last:
        evidence = f"event did not wake the ship loop: last wake {last:%H:%M}, no run of the loop since"
        return ProbeResult(FAILED, evidence, "Read the loop status: the ship loop is not running.")
    return ProbeResult(WORKED, f"{woken} wakes counted, the last at {last:%H:%M}; the ship loop ran after it")


def slack_user_read(context: RunContext) -> ProbeResult:
    return read_named_message(context.places["slack_user_read_message"])


def slack_mention_answered(context: RunContext) -> ProbeResult:
    """The latest admin message mentioning the bot while the run was open got its answer; a run posts as the bot."""
    mentions = PendingChatInjection.objects.filter(
        bot_mention=True, received_at__range=context.open_until_merged
    ).sent_by_owners(configured_slack_owner_ids())
    latest = mentions.order_by("-received_at").first()
    if latest is None:
        fix = "While a smoke run is open, mention the factory bot in the admin channel once."
        return ProbeResult(NOT_TESTABLE, "0 admin mentions read while the run was open", fix)
    read = f"{mentions.count()} admin mentions read"
    if latest.loop_replied_at is None:
        fix = "Read the Slack answer loop's last run: the message was stored and not answered."
        return ProbeResult(FAILED, f"{read}, the latest has no answer", fix)
    seconds = round((latest.loop_replied_at - latest.received_at).total_seconds())
    return ProbeResult(WORKED, f"{read}, the latest answered in {seconds} seconds")
