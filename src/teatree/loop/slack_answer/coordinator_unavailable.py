"""An admin's message the coordinator cannot answer yet: a factory health signal, never a notice to the admin.

The owner's message keeps the eyes reaction it already has and is answered when a coordinator runs; a task nothing else
reopens is queued again so it is never dropped. While the model lane itself blocks the coordinator, one tool-less
quick answer may answer their question, once per message: an answer, never a status sentence. The stall, with its
reason in plain words, is one health signal per message, resolved once the message no longer waits.
"""

import datetime as dt
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from time import monotonic
from typing import TYPE_CHECKING

from django.db.models import Q
from django.utils import timezone

from teatree.agents.coordinator_session import message_of
from teatree.agents.credential_owner import answers_to_own_pool
from teatree.core.admission.hold import AdmissionHold
from teatree.core.backend_protocols import MessagingBackend
from teatree.core.coordinator_turn import every_resident_coordinator
from teatree.core.factory.health_signal import HealthSignal
from teatree.core.managers_admission import seated_pending_rows
from teatree.core.modelkit.phases import COORDINATING_PHASE
from teatree.core.models import SessionCommand, Task, Ticket
from teatree.core.models.known_issue import KnownIssue
from teatree.core.models.types import CoordinatorUnavailableRecord
from teatree.core.task_dispatch import owner_message_hold, owner_message_in_flight
from teatree.credential_inventory import instance_ai_credentials
from teatree.loop.slack_answer.coordinator_conversation import never_ran
from teatree.loop.slack_answer.coordinator_keeper import QUICK_RESTARTS_SIGNALLED, quick_ends
from teatree.loop.slack_answer.coordinator_quick_answer import QUICK_ANSWER_TIMEOUT_SECONDS, quick_answer
from teatree.loop.slack_answer.coordinator_route import DELIVERY_UNKNOWN
from teatree.loop.slack_answer.orchestration import _slack_origin, started_by_the_keeper

if TYPE_CHECKING:
    from teatree.loop.slack_answer.cycle import SlackAnswerReport

logger = logging.getLogger(__name__)

UNAVAILABLE_REASONS = {
    "outage": "the model service is unreachable",
    "credential_exhausted": "the model credentials are used up",
    "credential_missing": "no model credential is configured",
    "usage_limit_parked": "the model's usage window is used up",
    "cli_too_old_for_model": "the model client on the box is out of date",
    "harness_config_invalid": "the model setup on the box is invalid",
}
REFUSED_REASON = "the reply the coordinator wrote was refused by the checks every message to an admin must pass"
REFUSED_KIND = "result_schema_invalid"
STALL_KIND = "coordinator_not_answering"
PARKED_REASON = "the model's usage window is used up"
NOT_STARTED_REASON = "it has not started: no worker has picked up the message"
UNCONFIRMED_REPLAY_REASON = (
    "its turn was lost, it was handed to the coordinator again, and the factory could not confirm it was received"
)
#: How each source of an admission hold reads on the health signal; the refusal's own text is never matched or shown.
_HOLD_WORDS = {
    AdmissionHold.MACHINE: "the machine is short of memory or disk",
    AdmissionHold.RESTARTING: "the factory is restarting for an update",
    AdmissionHold.PAUSED: "the factory is paused and takes no work right now",
    AdmissionHold.TOKENS: PARKED_REASON,
    AdmissionHold.UNREADABLE: "the factory could not measure its own load",
}
# The model lane itself is blocked: the coordinator cannot run, so a tool-less quick answer is tried first.
_QUICK_ANSWER_KINDS = frozenset({"outage", "credential_exhausted", "credential_missing", "usage_limit_parked"})
# Failure kinds no recovery sweep reopens: they would otherwise drop the owner's message.
_NEVER_REOPENED_BY_THE_SWEEP = frozenset(
    {"credential_exhausted", "credential_missing", "usage_limit_parked", "cli_too_old_for_model"}
)
LOOKBACK = dt.timedelta(hours=24)
NOT_STARTED_AFTER = dt.timedelta(minutes=2)
#: How long a message may wait behind an answer in progress before its wait is a stall.
WAITING_BEHIND_AN_ANSWER = dt.timedelta(minutes=10)
RETRY_AFTER = dt.timedelta(minutes=15)
MAX_LANE_ATTEMPTS = 96
MAX_QUICK_ANSWER_ATTEMPTS = 3
RECORD_KEY = "coordinator_unavailable_notices"
#: The least time worth giving one quick answer; with less left in the pass, the message waits for the next one.
QUICK_ANSWER_FLOOR_SECONDS = 5.0
_MESSAGE_TS = re.compile(r"Owner Slack message at ts=([0-9.]+)")


def announce_unavailable_coordinators(
    resolver: Callable[[str], MessagingBackend | None], report: "SlackAnswerReport"
) -> int:
    """Record each stalled message on the health signals, answer it quickly when it can be; keep every message."""
    now = timezone.now()
    announced = 0
    stalled: set[str] = set()
    busy = owner_message_in_flight()
    quick_answers = _QuickAnswerTime()
    affected = (
        Task.objects.filter(
            Q(status=Task.Status.FAILED, failure_kind__in=[*UNAVAILABLE_REASONS, REFUSED_KIND])
            | Q(status=Task.Status.PENDING, not_before__gt=now)
            | _never_started(now),
            phase=COORDINATING_PHASE,
            created_at__gte=now - LOOKBACK,
        )
        .select_related("ticket")
        .order_by("pk")
    )
    for task in affected:
        if _answered_since(task) or (busy and _next_in_line(task, now)):
            continue
        stalled.add(_stall_fingerprint(task))
        try:
            announced += _handle_stall(task, resolver(task.ticket.overlay), now, quick_answers)
        except (OSError, RuntimeError, ValueError) as exc:
            report.errors += 1
            logger.warning("Quick answer for coordinator task %s failed: %s", task.pk, exc)
        if task.status == Task.Status.FAILED and task.failure_kind in _NEVER_REOPENED_BY_THE_SWEEP:
            _keep_the_message(task, now)
    announced += _signal_unconfirmed_replays(now, stalled) + _signal_restart_loops(now, stalled)
    KnownIssue.objects.open().filter(kind=STALL_KIND).exclude(fingerprint__in=stalled).update(resolved_at=now)
    report.unavailable += announced
    return announced


def _signal_unconfirmed_replays(now: dt.datetime, stalled: set[str]) -> int:
    """A replay the factory could not confirm is never sent again, so its message stalls until it is answered."""
    newly_signalled = 0
    unconfirmed = SessionCommand.objects.filter(replayed_at__gte=now - LOOKBACK, outcome=DELIVERY_UNKNOWN)
    for command in unconfirmed.select_related("task__ticket"):
        message = message_of(command.command_id)
        if message is None or message.answered_at is not None:
            continue
        fingerprint = f"{STALL_KIND}:replay:{command.pk}"
        stalled.add(fingerprint)
        summary = _unanswered(UNCONFIRMED_REPLAY_REASON, sent_at=message.slack_ts)
        newly_signalled += _signal_stall(fingerprint, command.task, summary)
    return newly_signalled


def _signal_restart_loops(now: dt.datetime, stalled: set[str]) -> int:
    """A coordinator that keeps ending at once is restarted with a growing wait, and is a stall while it does."""
    newly_signalled = 0
    recent = every_resident_coordinator().filter(created_at__gte=now - LOOKBACK)
    for overlay in recent.values_list("ticket__overlay", flat=True).distinct():
        restarts = [quick.task for quick in quick_ends(overlay) if started_by_the_keeper(quick.task)]
        if len(restarts) < QUICK_RESTARTS_SIGNALLED:
            continue
        fingerprint = f"{STALL_KIND}:restarts:{overlay}"
        stalled.add(fingerprint)
        summary = f"The coordinator ended right after {len(restarts)} restarts in a row; it is restarted later."
        newly_signalled += _signal_stall(fingerprint, restarts[0], summary)
    return newly_signalled


def _never_started(now: dt.datetime) -> Q:
    """A coordinator task that sat unclaimed past the grace, not one parked on a usage window."""
    return (
        never_ran()
        & Q(
            status=Task.Status.PENDING,
            claimed_at__isnull=True,
            created_at__lte=now - NOT_STARTED_AFTER,
        )
        & (Q(not_before__isnull=True) | Q(not_before__lte=now))
    )


def _next_in_line(task: Task, now: dt.datetime) -> bool:
    """A message waiting behind an answer in progress, not yet for long: it is next, not stuck."""
    return task.status == Task.Status.PENDING and task.created_at > now - WAITING_BEHIND_AN_ANSWER


@dataclass
class _QuickAnswerTime:
    """The time one sweep pass may spend on quick answers: the pass runs inside the Slack cycle and must end."""

    spent: float = 0.0

    def left(self) -> float:
        return QUICK_ANSWER_TIMEOUT_SECONDS - self.spent

    def ask(self, task: Task, why: str) -> str | None:
        began = monotonic()
        try:
            return quick_answer(task, why, timeout_seconds=self.left())
        finally:
            self.spent += monotonic() - began


@dataclass(frozen=True)
class _Cause:
    """Why the coordinator is not answering, in plain words, and whether the model lane is what blocks it."""

    words: str
    model_lane_blocked: bool = False

    @staticmethod
    def model_wait(task: Task) -> str:
        """Why the model keeps *task* waiting: its window is used up, unless there is no credential it could use."""
        if answers_to_own_pool(task) or any(credential.usable for credential in instance_ai_credentials()):
            return PARKED_REASON
        return UNAVAILABLE_REASONS["credential_missing"]


def _cause(task: Task, now: dt.datetime) -> _Cause:
    if task.status == Task.Status.FAILED:
        return _Cause(UNAVAILABLE_REASONS[task.failure_kind], task.failure_kind in _QUICK_ANSWER_KINDS)
    if task.not_before is not None and task.not_before > now:
        return _Cause(_Cause.model_wait(task), model_lane_blocked=True)
    if hold := owner_message_hold():
        why = _Cause.model_wait(task) if hold is AdmissionHold.TOKENS else _HOLD_WORDS[hold]
        return _Cause(f"it has not started because {why}", hold is AdmissionHold.TOKENS)
    return _Cause(_why_not_started(task, now))


def _why_not_started(task: Task, now: dt.datetime) -> str:
    answering = Task.objects.filter(phase=COORDINATING_PHASE, status=Task.Status.CLAIMED).exclude(pk=task.pk)
    if answering.filter(ticket_id=task.ticket_id).exists():
        return "it has not started because an earlier message of the same conversation is still being answered"
    if answering.exists():
        return "it has not started because an answer in another conversation is still being written"
    # The live seat, not the stamp: a seat that lapsed with its window leaves the stamp behind.
    if seated_pending_rows(Task.objects.filter(pk=task.pk), now).exists():
        return "it has not started yet: it has its seat and waits for the coordinator worker"
    return NOT_STARTED_REASON


def _answered_since(task: Task) -> bool:
    """Whether a later coordinator task on the same conversation completed, so this one is no longer the news."""
    return Task.objects.filter(
        ticket_id=task.ticket_id, phase=COORDINATING_PHASE, status=Task.Status.COMPLETED, pk__gt=task.pk
    ).exists()


class _Quick(Enum):
    POSTED = "posted"
    ANSWERED_BEFORE = "answered before"
    WAIT = "wait for the next pass"
    NONE = "no quick answer"


def _handle_stall(
    task: Task, backend: MessagingBackend | None, now: dt.datetime, quick_answers: _QuickAnswerTime
) -> int:
    """1 when this pass newly signals the stall or posts a quick answer, else 0."""
    refused = task.status == Task.Status.FAILED and task.failure_kind == REFUSED_KIND
    cause = _Cause(REFUSED_REASON) if refused else _cause(task, now)
    quick = (
        _quick_answer_once(task, backend, now, cause, quick_answers)
        if cause.model_lane_blocked and backend is not None
        else _Quick.NONE
    )
    if quick is _Quick.WAIT:
        return 0
    newly_signalled = _signal_stall(_stall_fingerprint(task), task, _unanswered(cause.words))
    return int(newly_signalled or quick is _Quick.POSTED)


def _stall_fingerprint(task: Task) -> str:
    return f"{STALL_KIND}:{task.pk}"


def _unanswered(why: str, *, sent_at: str = "") -> str:
    message = f"message of Slack timestamp {sent_at}" if sent_at else "message"
    return f"An admin's {message} to the coordinator is not answered: {why}."


def _signal_stall(fingerprint: str, task: Task, summary: str) -> bool:
    new = not KnownIssue.objects.open().filter(fingerprint=fingerprint).exists()
    KnownIssue.objects.record_reactive(
        HealthSignal(
            fingerprint=fingerprint,
            severity=KnownIssue.Severity.WARNING,
            kind=STALL_KIND,
            overlay=task.ticket.overlay,
            summary=summary,
            evidence_url=task.ticket.issue_url,
        )
    )
    return new


def _quick_answer_once(
    task: Task, backend: MessagingBackend, now: dt.datetime, cause: _Cause, quick_answers: _QuickAnswerTime
) -> _Quick:
    ticket = task.ticket
    ticket.refresh_from_db(fields=["extra"])
    records: dict[str, CoordinatorUnavailableRecord] = (ticket.extra or {}).get(RECORD_KEY) or {}
    record = records.get(str(task.pk)) or {}
    previous = record.get("answer")
    attempts = record.get("attempts", 0)
    if record.get("posted"):
        return _Quick.ANSWERED_BEFORE
    channel, ts = _where_to_reply(task)
    # A model is asked on the first attempt only; later attempts only retry posting the text it gave.
    if attempts >= MAX_QUICK_ANSWER_ATTEMPTS or (attempts and not previous) or not (channel and ts):
        return _Quick.NONE
    if not previous and quick_answers.left() < QUICK_ANSWER_FLOOR_SECONDS:
        return _Quick.WAIT
    record = {
        "task": task.pk,
        "attempts": attempts + 1,
        "posted": False,
        "at": record.get("at", now.isoformat(timespec="seconds")),
    }
    # The attempt is counted before the text is built: a model call killed mid-tick still uses one attempt.
    _store(ticket, task, {**record, "answer": previous} if previous else record, prune=_outdated(records, task, now))
    text = previous or quick_answers.ask(task, cause.words)
    if not text:
        return _Quick.NONE
    _store(ticket, task, {**record, "answer": text})
    try:
        sent = backend.post_reply(channel=channel, ts=ts, text=text)
    except ValueError:
        # A text the checks refused would be refused again word for word: it is dropped, the stall stays signalled.
        _store(ticket, task, record)
        raise
    if sent.get("ok") is not True:
        return _Quick.NONE
    _store(ticket, task, {**record, "answer": text, "posted": True})
    return _Quick.POSTED


def _store(
    ticket: Ticket, task: Task, record: CoordinatorUnavailableRecord, *, prune: list[tuple[str, str]] | None = None
) -> None:
    ticket.merge_extra(merge_into_dicts={RECORD_KEY: {str(task.pk): dict(record)}}, pop_keys=prune)


def _outdated(notices: dict[str, CoordinatorUnavailableRecord], task: Task, now: dt.datetime) -> list[tuple[str, str]]:
    """The records of other messages the sweep can no longer reach: finished before its lookback, or gone."""
    others = {key for key in notices if key != str(task.pk)}
    if not others:
        return []
    still_read = Task.objects.filter(pk__in=[key for key in others if key.isdigit()]).filter(
        Q(status__in=Task.Status.active()) | Q(created_at__gte=now - LOOKBACK)
    )
    kept = {str(pk) for pk in still_read.values_list("pk", flat=True)}
    return [(RECORD_KEY, key) for key in sorted(others - kept)]


def _where_to_reply(task: Task) -> tuple[str, str]:
    origin = _slack_origin(task)
    match = _MESSAGE_TS.search(task.execution_reason or "")
    return str(origin.get("channel") or ""), match.group(1) if match else str(origin.get("slack_ts") or "")


def _keep_the_message(task: Task, now: dt.datetime) -> None:
    if task.attempts.count() >= MAX_LANE_ATTEMPTS:
        return
    if task.reopen():
        Task.objects.filter(pk=task.pk).update(not_before=now + RETRY_AFTER)
