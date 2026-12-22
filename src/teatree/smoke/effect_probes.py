"""Read-only probes that prove an automation by what it produced, compared with the work that was waiting for it.

Each probe answers about the last window the automation should have acted in, says whether that window fell before
or after the deploy, and reads "nothing was waiting" as worked, never "did nothing".
"""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from teatree import paths
from teatree.core.answering.appliers import APPLY_FAILED_AUDIT_ACTION
from teatree.core.modelkit.phases import EVALS_PHASE
from teatree.core.models import ConsolidatedMemory, DeferredQuestion, EvalRunRecord, KnownIssue, Loop, Task
from teatree.core.models.deferred_question import DeferredQuestionAudit
from teatree.core.models.dream_run_marker import DreamRunMarker
from teatree.core.models.intake_scan_cursor import IntakeScanCursor
from teatree.core.models.mode_shape import BACKUP_LOOP
from teatree.core.models.own_mr_status import OwnMrStatus
from teatree.core.models.pull_main_clone_marker import PullMainCloneMarker
from teatree.core.models.resource_pressure_marker import ResourcePressureMarker
from teatree.generation import current_generation, short_sha
from teatree.loops.dream.loop import DREAM_LOOP_NAME
from teatree.loops.enable_verdict import loop_admits
from teatree.loops.tick_outcome import silence_fingerprint
from teatree.loops.worker_health import HEARTBEAT_NAME, heartbeat_dir, read_fields
from teatree.smoke.effect_window import EffectWindow
from teatree.smoke.smoke_rubric import FAILED, NOT_TESTABLE, WORKED, ProbeResult
from teatree.types import AdminCardKind
from teatree.utils.django_db.backup import BACKUP_DIR_NAMESPACE, BackupArtifact

DAY = timedelta(days=1)
#: How long a new admin card may wait for its first Slack post.
CARD_POST_GRACE = timedelta(minutes=30)


def dream_lessons_reach_a_card(window: EffectWindow) -> ProbeResult:
    marker = DreamRunMarker.objects.filter(name=DreamRunMarker.NAME).first()
    last_pass = marker.last_attempted_at if marker is not None else None
    since = window.since(DREAM_LOOP_NAME, default=DAY)
    if not window.contains(last_pass, since=since):
        fix = "Read the dream pass line of the worker log: the nightly pass did not run."
        return ProbeResult(FAILED, f"no dream pass in its window; last pass {window.side(last_pass)}", fix)
    waiting = ConsolidatedMemory.objects.needs_ticket().count()
    posted = DeferredQuestion.objects.filter(
        dedupe_marker__startswith=AdminCardKind.DREAM_LESSON, created_at__lte=window.now
    ).exclude(slack_ts="")
    newest = posted.order_by("-created_at").values_list("created_at", flat=True).first()
    open_card = posted.filter(answered_at__isnull=True, dismissed_at__isnull=True).exists()
    reading = f"{waiting} lessons waiting; last pass {window.side(last_pass)}; newest digest card {window.side(newest)}"
    if not waiting or open_card or window.contains(newest, since=since):
        return ProbeResult(WORKED, reading)
    stop = marker.queue_failure if marker is not None and marker.queue_failure else "none recorded"
    fix = "Read the dream pass line: the lessons stopped before the digest card. Queue stop recorded: " + stop
    return ProbeResult(FAILED, f"{reading}; no digest card reached Slack in the window", fix)


def evals_measure_the_running_commit(_window: EffectWindow) -> ProbeResult:
    sha = current_generation()
    if not sha:
        return ProbeResult(NOT_TESTABLE, "no image commit: a source checkout keeps the weekday eval rule")
    complete = EvalRunRecord.objects.complete_full_run_on(sha)
    if complete is not None:
        reading = (
            f"full baseline run #{complete.pk} on {short_sha(sha)}: {complete.passed} passed, {complete.failed} failed"
        )
        if complete.failed:
            return ProbeResult(FAILED, reading, "Read the failed scenarios of that run: t3 eval history.")
        return ProbeResult(WORKED, reading)
    running = Task.objects.filter(phase=EVALS_PHASE, status__in=Task.Status.active()).exists()
    if running:
        return ProbeResult(
            NOT_TESTABLE,
            f"the full baseline of {short_sha(sha)} is still queued or running; a red end raises evals-red",
        )
    newest = EvalRunRecord.objects.full_runs_on(sha).order_by("-started_at").first()
    if newest is None:
        fix = "Read the evals loop's hold in t3 loop status: the full baseline of the new commit never started."
        return ProbeResult(FAILED, f"no full baseline run started on {short_sha(sha)}", fix)
    reading = f"full baseline run #{newest.pk} on {short_sha(sha)} graded {newest.executed} of {newest.total}"
    return ProbeResult(FAILED, reading, "Read that run's skipped and errored scenarios: t3 eval history.")


def admin_cards_reach_slack(window: EffectWindow) -> ProbeResult:
    late = DeferredQuestion.unmirrored_pending().filter(created_at__lt=window.now - CARD_POST_GRACE).count()
    posted = (
        DeferredQuestion.objects.filter(created_at__range=window.bounds(window.now - DAY)).exclude(slack_ts="").count()
    )
    reading = f"{posted} admin cards posted in the last day, {late} older than 30 minutes never posted"
    if late:
        return ProbeResult(
            FAILED, reading, "Read the card mirror lines of the worker log: the cards stopped before Slack."
        )
    return ProbeResult(WORKED, reading)


type EffectProbe = Callable[[EffectWindow], ProbeResult]


def _switched_off(loop: str) -> ProbeResult | None:
    if loop_admits(loop):
        return None
    return ProbeResult(NOT_TESTABLE, f"the loop {loop} is switched off by its row or the active preset")


def _stamped_since(loop: str, label: str, moment: datetime | None, window: EffectWindow, fix: str) -> ProbeResult:
    """Worked when *moment*, when the loop last left its effect, falls inside the loop's last window."""
    if (off := _switched_off(loop)) is not None:
        return off
    since = window.since(loop, default=DAY)
    reading = f"{label} last {window.side(moment)}"
    if not window.contains(moment, since=since):
        return ProbeResult(FAILED, f"{reading}; nothing in the window since {window.side(since)}", fix)
    return ProbeResult(WORKED, reading)


def phase_task_queued(loop: str, phase: str) -> EffectProbe:
    """A scheduled loop queued its task in the window, or named why not; a silent tick is red."""

    def probe(window: EffectWindow) -> ProbeResult:
        if (off := _switched_off(loop)) is not None:
            return off
        since = window.since(loop, default=DAY)
        ticked = Loop.objects.filter(name=loop).values_list("last_attempt_at", flat=True).first()
        if not window.contains(ticked, since=since):
            fix = f"Read t3 loop status: {loop} did not tick in its window."
            return ProbeResult(FAILED, f"no tick of {loop} since {window.side(since)}; last {window.side(ticked)}", fix)
        queued = Task.objects.filter(phase=phase, created_at__range=window.bounds(since)).count()
        silent = KnownIssue.objects.filter(fingerprint=silence_fingerprint(loop), resolved_at__isnull=True).exists()
        reading = f"{queued} {phase} tasks queued since {window.side(since)}"
        if silent:
            fix = f"Read t3 loop status: {loop} ticked with neither a task nor a named reason."
            return ProbeResult(FAILED, f"{reading}; its ticks are silent", fix)
        if queued:
            return ProbeResult(WORKED, reading)
        return ProbeResult(WORKED, f"{reading}; each tick named why nothing was owed")

    return probe


class MarkerProbes:
    """Each automation proven by the marker it stamps when it acts, read against its own last window."""

    @staticmethod
    def backup_written(window: EffectWindow) -> ProbeResult:
        backups = paths.DATA_DIR / BACKUP_DIR_NAMESPACE
        fix = "Check the db_backup worker log and verify the newest control-database snapshot."
        try:
            latest = BackupArtifact.latest(backups, now=window.now, allow_older=False)
        except OSError as exc:
            return _switched_off(BACKUP_LOOP) or ProbeResult(FAILED, f"cannot read the backup snapshot: {exc}", fix)
        moment = latest.at if latest is not None else None
        result = _stamped_since(BACKUP_LOOP, "control-database snapshot", moment, window, fix)
        if result.result != WORKED or latest is None:
            return result
        return ProbeResult(WORKED, f"{result.evidence}; {latest.size} bytes")

    @staticmethod
    def clones_pulled(window: EffectWindow) -> ProbeResult:
        newest = PullMainCloneMarker.objects.order_by("-last_pull_at").values_list("last_pull_at", flat=True).first()
        fix = "Read the housekeeping lines of the worker log: no main clone was pulled in its window."
        return _stamped_since("housekeeping", "main clone pull", newest, window, fix)

    @staticmethod
    def pressure_measured(window: EffectWindow) -> ProbeResult:
        newest = ResourcePressureMarker.objects.order_by("-last_run_at").values_list("last_run_at", flat=True).first()
        fix = "Read the resource_pressure lines of the worker log: the host was not measured in its window."
        return _stamped_since("resource_pressure", "host pressure measurement", newest, window, fix)

    @staticmethod
    def intake_read_the_forge(window: EffectWindow) -> ProbeResult:
        newest = (
            IntakeScanCursor.objects.exclude(last_complete_at=None)
            .order_by("-last_complete_at")
            .values_list("last_complete_at", flat=True)
            .first()
        )
        fix = "Read the issue intake lines of the worker log: no complete scan of the intake projects in its window."
        return _stamped_since("issue_implementer", "complete intake scan", newest, window, fix)


def dispatch_claims_waiting_work(window: EffectWindow) -> ProbeResult:
    since = window.since("dispatch", default=timedelta(minutes=15))
    waited = Task.objects.filter(status=Task.Status.PENDING, admitted_at__lt=since).count()
    claimed = Task.objects.filter(claimed_at__range=window.bounds(since)).count()
    reading = f"{claimed} tasks claimed since {window.side(since)}, {waited} admitted tasks waiting longer"
    if waited and not claimed:
        return ProbeResult(FAILED, reading, "Read t3 worker status: admitted work waits and nothing is claimed.")
    return ProbeResult(WORKED, reading)


def merge_requests_cared_for(window: EffectWindow) -> ProbeResult:
    if (off := _switched_off("ship")) is not None:
        return off
    current = OwnMrStatus.objects.current(now=window.now)
    if not current.exists():
        return ProbeResult(NOT_TESTABLE, "no own merge request is open, so there is nothing to sync or repair")
    stuck = OwnMrStatus.objects.stuck(now=window.now).count()
    reading = f"{current.count()} own merge requests read in the last hour, {stuck} red past the bound with no action"
    if stuck:
        return ProbeResult(FAILED, reading, "Read t3 loop status for the ship loop: a red merge request is left alone.")
    return ProbeResult(WORKED, reading)


def card_answers_applied(window: EffectWindow) -> ProbeResult:
    since = window.now - DAY
    applied = DeferredQuestion.objects.filter(applied_at__range=window.bounds(since)).count()
    failed = DeferredQuestionAudit.objects.filter(
        action=APPLY_FAILED_AUDIT_ACTION, resolved_at__range=window.bounds(since)
    ).count()
    reading = f"{applied} card answers applied in the last day, {failed} failed to apply"
    if failed:
        return ProbeResult(FAILED, reading, "Read the card audit rows with action apply_failed for the reason.")
    return ProbeResult(WORKED, reading)


#: How old the worker's heartbeat may be before the worker counts as not polling.
HEARTBEAT_GRACE = timedelta(minutes=5)


def worker_heartbeat_fresh(window: EffectWindow) -> ProbeResult:
    fields = read_fields(heartbeat_dir() / HEARTBEAT_NAME) or {}
    epoch = fields.get("epoch", "")
    try:
        beat = datetime.fromtimestamp(int(epoch), tz=UTC)
    except (OSError, OverflowError, ValueError):
        beat = None
    reading = f"last worker heartbeat {window.side(beat)}"
    if not window.contains(beat, since=window.now - HEARTBEAT_GRACE):
        return ProbeResult(FAILED, reading, "Read the worker log: its poll stopped writing the heartbeat.")
    return ProbeResult(WORKED, f"{reading}, admission {fields.get('admission', 'unknown')}")
