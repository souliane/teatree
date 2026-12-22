"""The coordinator checks the worker runs: the level check on a made-up sender, and the coordinator's own signals."""

import logging

from django.db import transaction

from teatree.core.backend_factory import messaging_from_overlay
from teatree.core.backend_protocols import MessagingBackend
from teatree.core.factory.coordinator_health import coordinator_signals
from teatree.core.modelkit.phases import COORDINATING_PHASE
from teatree.core.models import PendingChatInjection, Task
from teatree.loop.slack_answer.coalescing import _Unit
from teatree.loop.slack_answer.report import SlackAnswerReport
from teatree.smoke.smoke_rubric import BLOCKED, FAILED, WORKED, ProbeResult
from teatree.smoke.worker_probes import RunContext

logger = logging.getLogger(__name__)

UNKNOWN_SENDER = "smoke-unknown-sender"
CANNED_TEXT = "Smoke test: this message comes from a sender the factory does not know."
_LEVEL_FIX = "Read asker_level and the registered operators: only a known sender may reach the coordinator."
_LATENCY_KIND = "coordinator_latency"


def _what_the_route_did(backend: MessagingBackend, context: RunContext, sender: str) -> str:
    """Offer one stored message from *sender* to the route and say what it did with it; ``""`` when nothing."""
    from teatree.loop.slack_answer.coordinator_route import route_to_coordinator

    report = SlackAnswerReport()
    coordinating = Task.objects.filter(phase=COORDINATING_PHASE)
    before = coordinating.count()
    message = PendingChatInjection.objects.create(
        overlay=context.ticket.overlay,
        channel=context.places.get("admin_channel", ""),
        slack_ts=f"smoke-{context.ticket.pk}",
        user_id=sender,
        text=CANNED_TEXT,
    )
    try:
        with transaction.atomic():
            route_to_coordinator(backend, _Unit(rows=[message]), report, None)
    except Exception as exc:  # the route raises only once it is past the level check, the defect looked for
        logger.warning("smoke: the coordinator route went on for an unknown sender", exc_info=True)
        return f"the route went on, {type(exc).__name__}"
    message.refresh_from_db()
    started = coordinating.count() - before
    taken = report.dispatched + report.steered + report.held + report.stopped
    claimed = message.loop_replied_at is not None
    return f"{started} tasks started, {taken} messages taken" if started or taken or claimed else ""


def unknown_sender_is_refused(context: RunContext, *, sender: str = UNKNOWN_SENDER) -> ProbeResult:
    """For a sender the factory does not know nothing may start; whatever the route did is rolled back."""
    backend = messaging_from_overlay(context.ticket.overlay)
    if backend is None:
        return ProbeResult(BLOCKED, "no messaging backend is configured", "Configure the overlay's chat connector.")
    with transaction.atomic():
        went_on = _what_the_route_did(backend, context, sender)
        transaction.set_rollback(True)
    if went_on:
        return ProbeResult(FAILED, f"coordinator level open: {went_on}", _LEVEL_FIX)
    return ProbeResult(WORKED, "0 tasks started, 0 messages taken for an unknown sender")


def coordinator_is_answering(_context: RunContext) -> ProbeResult:
    """Read the coordinator's own latency signals: none means no admin message is unanswered and none is parked."""
    read = coordinator_signals()
    late = [signal.summary for signal in read.signals if signal.kind == _LATENCY_KIND]
    if read.unread:
        return ProbeResult(
            BLOCKED, f"{len(read.unread)} coordinator readings could not be read", "Read the worker log."
        )
    if late:
        fix = "Read the coordinator's last task: an admin message waits, or its task is parked on a usage window."
        return ProbeResult(FAILED, f"coordinator not answering: {'; '.join(late)}", fix)
    return ProbeResult(WORKED, "unanswered 0, parked 0")
