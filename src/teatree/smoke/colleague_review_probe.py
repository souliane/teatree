"""The smoke check that a colleague's merge request posted in the review channel reaches a reviewer task.

Four readings, each with its own fix: the real review-channel scan ends inside its budget or moves its cursor on,
a new broadcast of an open colleague merge request is dispatched to a reviewer, colleague reviews may run now
and their channel and forge can be read, and no broadcast, read or left for the next pass, has waited longer
than :data:`STALL_AFTER` with no reviewer task.
"""

import time
from dataclasses import dataclass
from datetime import timedelta
from typing import Final

from teatree.core.backend_factory import iter_overlay_backends
from teatree.core.colleague_actions import COLLEAGUE_PR_REVIEW
from teatree.core.factory.phase_task_mint import open_task_in_phase
from teatree.core.mode_resolution import resolve_active_mode
from teatree.core.modelkit.review_state import review_discharged_at
from teatree.core.models import ScannerFault, Ticket
from teatree.core.models.ticket_external_review import REVIEW_PHASE
from teatree.core.models.ticket_review_admission import SKIP_REASON_KEY
from teatree.loop.job_identity import _ScannerJob
from teatree.loop.scanner_factories import _slack_broadcasts_scanner_for
from teatree.loop.scanners.slack_broadcasts import SlackBroadcastsScanner
from teatree.loops.enable_verdict import EnablePlanes
from teatree.loops.review.loop import MINI_LOOP as REVIEW_LOOP
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.smoke.review_channel_pass import ChannelPass, broadcast_again, measure_pass
from teatree.smoke.smoke_rubric import BLOCKED, FAILED, NOT_TESTABLE, WORKED, ProbeResult
from teatree.smoke.worker_probes import RunContext
from teatree.types import ts_seconds

STALL_AFTER: Final = timedelta(hours=4)
_CANDIDATES: Final = 3
_BY_WEIGHT: Final = (FAILED, BLOCKED, NOT_TESTABLE, WORKED)


@dataclass(frozen=True, slots=True)
class _Reading:
    name: str
    result: str
    evidence: str
    fix: str = ""


def colleague_review_path(_context: RunContext) -> ProbeResult:
    allowed = _allowed_now()
    backend = next((found for found in iter_overlay_backends() if found.name == FACTORY_OVERLAY), None)
    if backend is None or backend.messaging is None:
        fix = "Store the factory's Slack token."
        return _verdict(
            [allowed, _Reading("channel", FAILED, f"the {FACTORY_OVERLAY} overlay has no Slack connection", fix)]
        )
    if (scanner := _slack_broadcasts_scanner_for(backend)) is None:
        fix = "Declare the review channel in DefaultOverlayConfig.get_review_broadcast_channels."
        return _verdict([allowed, _Reading("channel", FAILED, "no review channel is set", fix)])
    if allowed.result != WORKED:
        return _verdict([allowed, _Reading("scan", BLOCKED, "not run: the loop would not scan the channel now")])
    passed = measure_pass(scanner)
    readable = _readable(passed)
    rebroadcast = (
        _rebroadcast(scanner, passed)
        if readable.result == WORKED
        else _Reading("new broadcast", BLOCKED, "not posted: the channel or the forge cannot be read")
    )
    return _verdict([_within_budget(scanner, passed), allowed, readable, rebroadcast, _stalled(passed)])


def _allowed_now() -> _Reading:
    planes = EnablePlanes.resolve()
    if refusal := planes.refusal(REVIEW_LOOP.name):
        return _Reading("allowed now", FAILED, f"the {REVIEW_LOOP.name} loop does not run now", f"It is {refusal}.")
    resolved = resolve_active_mode()
    if resolved.fail_open:
        fix = "Read t3 loop preset show and repair the preset rows."
        return _Reading("allowed now", FAILED, "the active preset could not be read", fix)
    if not resolved.mode.allows(COLLEAGUE_PR_REVIEW):
        evidence = f"the preset {resolved.name} holds colleague reviews now ({resolved.reason or resolved.source})"
        fix = f"Allow {COLLEAGUE_PR_REVIEW} in the preset {resolved.name} for the hours colleagues post, then rerun."
        return _Reading("allowed now", FAILED, evidence, fix)
    return _Reading("allowed now", WORKED, f"the {REVIEW_LOOP.name} loop runs and the preset {resolved.name} allows it")


def _within_budget(scanner: SlackBroadcastsScanner, passed: ChannelPass) -> _Reading:
    measured = (
        f"{passed.read} messages fetched and {passed.read - passed.left} handled in {passed.seconds:.0f} s "
        f"of the {passed.budget:.0f} s budget, {len(passed.intents)} review signals kept"
    )
    shrink = f"Make the review-channel scan end inside its {passed.budget:.0f} s budget."
    fault = ScannerFault.objects.filter(
        scanner=_ScannerJob(scanner=scanner, overlay=FACTORY_OVERLAY).label, healed_at__isnull=True
    ).first()
    if fault is not None:
        evidence = f"the loop's last pass failed at {fault.last_failed_at:%Y-%m-%d %H:%M} ({fault.error_class}); "
        return _Reading("scan budget", FAILED, evidence + measured, shrink)
    if passed.seconds > passed.budget:
        return _Reading("scan budget", FAILED, measured, shrink)
    if passed.left:
        evidence = f"{measured}; cut by its deadline with {passed.left} broadcasts left for the next pass"
        if passed.window < passed.budget:
            fix = f"Rerun the check when the follow-up leaves the scan its {passed.budget:.0f} s budget."
            return _Reading("scan budget", BLOCKED, f"{evidence}, in a {passed.window:.0f} s window", fix)
        if passed.stuck:
            fix = (
                "Read why the review-channel scan stores no new cursor: each cut pass restarts where the last one did."
            )
            return _Reading(
                "scan budget", FAILED, f"{evidence}; the stored cursor did not move since the last pass", fix
            )
        return _Reading("scan budget", WORKED, f"{evidence}, which resumes after the last one read")
    return _Reading("scan budget", WORKED, measured)


def _readable(passed: ChannelPass) -> _Reading:
    if passed.refused:
        codes = ", ".join(sorted(set(passed.refused.values())))
        fix = "Invite the factory bot into the review channel, then rerun the check."
        return _Reading("readable", FAILED, f"the bot cannot read the review channel ({codes})", fix)
    if passed.failure:
        fix = "Read the forge token of the factory: it must read the colleagues' merge requests."
        return _Reading("readable", FAILED, f"the forge refused the scan ({passed.failure})", fix)
    if passed.unreadable:
        repositories = ", ".join(passed.unreadable)
        fix = f"Give the factory's forge account read access to {repositories}, then rerun the check."
        return _Reading("readable", FAILED, f"the forge account cannot read {repositories}", fix)
    return _Reading(
        "readable", WORKED, f"the channel and {len(passed.open_merge_requests)} open merge requests were read"
    )


def _rebroadcast(scanner: SlackBroadcastsScanner, passed: ChannelPass) -> _Reading:
    attempts = [broadcast_again(scanner, passed, url) for url in passed.open_merge_requests[:_CANDIDATES]]
    if dispatched := next((attempt for attempt in attempts if attempt.reviewer_dispatches), None):
        return _Reading("new broadcast", WORKED, f"a new broadcast of {dispatched.url} is dispatched to a reviewer")
    if dropped := [attempt.url for attempt in attempts if attempt.intents]:
        evidence = f"a new broadcast of {', '.join(dropped)} signals a review the dispatch drops"
        return _Reading("new broadcast", FAILED, evidence, "Read gate_review_intent: it drops a colleague review.")
    evidence = "no open colleague merge request owes a review" if attempts else "no open colleague merge request"
    fix = "Rerun the check once a colleague posts a merge request in the review channel."
    return _Reading("new broadcast", NOT_TESTABLE, f"{evidence} in the review channel", fix)


def _stalled(passed: ChannelPass) -> _Reading:
    now = time.time()
    ages = {url: now - ts for url, ts in passed.unreached}
    ages |= {
        str(intent.payload["mr_url"]): now - ts_seconds(str(intent.payload["ts"]), strict=True)
        for intent in passed.intents
    }
    heads = {str(intent.payload["mr_url"]): str(intent.payload.get("head_sha") or "") for intent in passed.intents}
    heads = {url: heads.get(url, "") for url in ages}
    waited = {url: age / 3600 for url, age in ages.items() if age > STALL_AFTER.total_seconds()}
    tickets = {
        ticket.issue_url: ticket for ticket in Ticket.objects.filter(issue_url__in=waited, role=Ticket.Role.REVIEWER)
    }
    owed = {url: hours for url, hours in waited.items() if url not in tickets or not _covered(tickets[url], heads[url])}
    reasons = {url: str(tickets[url].extra.get(SKIP_REASON_KEY) or "") for url in owed if url in tickets}
    silent = [f"{url} ({hours:.0f} h)" for url, hours in owed.items() if not reasons.get(url)]
    waiting = [f"{url} ({hours:.0f} h, {reasons[url]})" for url, hours in owed.items() if reasons.get(url)]
    held = f"; waiting with a recorded reason: {', '.join(waiting)}" if waiting else ""
    if silent:
        evidence = f"waited over {STALL_AFTER.total_seconds() / 3600:.0f} h with no reviewer task: {', '.join(silent)}"
        fix = f"Read why the review loop minted no reviewing task for {', '.join(silent)}."
        return _Reading("stalled", FAILED, evidence + held, fix)
    return _Reading("stalled", WORKED, f"no broadcast waits without a reviewer task{held}")


def _covered(reviewer: Ticket, head_sha: str) -> bool:
    if open_task_in_phase(reviewer, phase=REVIEW_PHASE) is not None:
        return True
    if not head_sha:
        return reviewer.state == Ticket.State.REVIEW_DELIVERED
    return review_discharged_at(reviewer.extra, head_sha)


def _verdict(readings: list[_Reading]) -> ProbeResult:
    result = next(weight for weight in _BY_WEIGHT if any(reading.result == weight for reading in readings))
    return ProbeResult(
        result,
        "; ".join(f"{reading.name}: {reading.evidence}" for reading in readings),
        " ".join(reading.fix for reading in readings if reading.result != WORKED and reading.fix),
    )
