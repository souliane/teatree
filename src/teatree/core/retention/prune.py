"""Retention for the high-churn control-DB tables.

One ordered lane table drives both the dry run and the delete, so the plan and the
apply cannot disagree about a lane's row set. In run order: limit-park ``TaskAttempt``
rows older than a week (a park returns its task to PENDING, so no task-history lane
reaches it while that task is active); the FAILED, then the COMPLETED ``Task`` rows of
quiescent tickets (:mod:`teatree.core.retention.ticket_history`) with their attempts by
CASCADE, so failed history goes before completed history; ``BotPing`` payloads, blanked
rather than deleted because dedup reads the key and status; settled ``IncomingEvent``
rows; ``TicketTransition`` rows that record no edge on a finished ticket; replied or foreign ``PendingChatInjection``
rows; sent ``BotPing`` text; the message text of settled ``RedCardSignal`` rows; private
issue-judgment ``SendAudit`` rows older than 30 days, and the copied text of every other
``SendAudit`` row of that age; ``DBTaskResult`` through ``django_tasks_db``'s own prune.

Every lane deletes through the ORM, in short committed batches of pks re-filtered through
its predicate, so a batch holds its row locks briefly and an interrupted pass only leaves
fewer rows. The scheduled pass (``teatree.loops.timer_reconciler.prune_task_results``)
runs hourly under a shared batch budget spent in lane order; the operator's
``t3 <overlay> retention prune --apply`` drains with no budget. :func:`plan_retention`
reads only; :func:`apply_retention` is the path that deletes.
"""

import dataclasses
import datetime as dt
import functools
import time
from collections.abc import Callable

from django.db import models, transaction
from django.utils import timezone

from teatree.core.factory.factory_signals import FACTORY_LOOKBACK_DAYS
from teatree.core.models import (
    BotPing,
    ForgeIngestCounter,
    IncomingEvent,
    IntentClassification,
    ReplyDispatch,
    SendAudit,
    Task,
    TaskAttempt,
)
from teatree.core.models.transition import TicketTransition
from teatree.core.models.usage_window_state import PARK_ATTEMPT_RETENTION_DAYS
from teatree.core.retention.slack_rows import (
    DM_RETENTION_DAYS,
    LONG_PAYLOAD_RETENTION_DAYS,
    SENT_TEXT_RETENTION_DAYS,
    blank_sent_summaries,
    blank_sent_text,
    blank_signal_text,
    dashboard_post_rows,
    pending_rows,
    sent_summary_rows,
    sent_text_rows,
    settled_signal_rows,
)
from teatree.core.retention.task_results import (
    prunable_task_results,
    prune_finished_task_results,
    task_results_are_stored_in_the_db,
)
from teatree.core.retention.ticket_history import prunable_tasks
from teatree.core.send_proxy import PRIVATE_JUDGMENT_DESTINATION_PREFIX

#: Rows per committed batch: small enough that a competing writer waits well under the lock timeout.
BATCH_SIZE = 200
#: A task batch stops before its cascade passes this many attempts; one task alone may exceed it.
TASK_BATCH_MAX_ATTEMPTS = 1_000
#: Non-empty batches one scheduled pass may commit across all budgeted lanes.
SCHEDULED_MAX_BATCHES = 10

#: A quiet finished ticket's task history is kept this long; ``max`` against the factory lookback is the floor.
TASK_ATTEMPT_RETENTION_DAYS = 60
TASK_RESULT_RETENTION_DAYS = 3
#: Post-mortem material only: settled inbound events and sent notification payloads.
POST_MORTEM_RETENTION_DAYS = LONG_PAYLOAD_RETENTION_DAYS
PARK_TABLE = "TaskAttempt (park)"
FAILED_TASK_TABLE = "Task (failed)"
COMPLETED_TASK_TABLE = "Task (completed)"
PING_PAYLOAD_TABLE = "BotPing (payload)"
INCOMING_EVENT_TABLE = "IncomingEvent"
FORGE_EVENT_TABLE = "IncomingEvent (forge)"
FORGE_EVENT_RETENTION_DAYS = 8
COUNTER_TABLE = "ForgeIngestCounter"
#: One day past the 7-day window a transport is proven over.
COUNTER_RETENTION_DAYS = 8
TRANSITION_TABLE = "TicketTransition"
TASK_RESULT_TABLE = "DBTaskResult"
PENDING_DM_TABLE = "PendingChatInjection"
DASHBOARD_POST_TABLE = "DashboardPost"
SENT_TEXT_TABLE = "BotPing (sent text)"
SIGNAL_TEXT_TABLE = "RedCardSignal (message text)"
PRIVATE_JUDGMENT_TABLE = "SendAudit (private judgment)"
SENT_SUMMARY_TABLE = "SendAudit (sent text)"

_NO_RESULT_TABLE = "the default task backend does not store results in the DB"

#: The models deleting an ``IncomingEvent`` cascades into; a test pins this to the model registry.
EVENT_CASCADE_CHILDREN: tuple[type[models.Model], ...] = (IntentClassification, ReplyDispatch)


@dataclasses.dataclass(frozen=True, slots=True)
class TableRetention:
    """One lane's outcome — planned (would act on) or applied (acted on)."""

    table: str
    retention_days: int
    #: Rows deleted; a compacting lane deletes none and reports ``compacted`` instead.
    rows: int
    #: Child rows the delete cascades into; a task lane leaves out the park rows lane 1 owns.
    cascaded: int = 0
    compacted: int = 0
    disabled: bool = False
    reason: str = ""
    #: False for a lane whose rule is redundancy rather than age.
    aged: bool = True
    batches: int = 0
    #: The longest batch's time holding its row locks.
    max_batch_ms: int = 0


@dataclasses.dataclass(frozen=True, slots=True)
class RetentionPlan:
    now: dt.datetime
    tables: tuple[TableRetention, ...]
    applied: bool = False
    #: The batch budget ran out while a lane still had rows; the next pass continues.
    budget_exhausted: bool = False

    @property
    def total_rows(self) -> int:
        return sum(table.rows for table in self.tables)

    @property
    def total_compacted(self) -> int:
        return sum(table.compacted for table in self.tables)

    def counts(self) -> dict[str, int]:
        return {
            **{table.table: table.rows + table.compacted for table in self.tables},
            "cascaded": sum(table.cascaded for table in self.tables),
            "max_batch_ms": max((table.max_batch_ms for table in self.tables), default=0),
            "budget_exhausted": int(self.budget_exhausted),
        }


@dataclasses.dataclass(frozen=True, slots=True)
class Lane:
    table: str
    days: int
    resolve: Callable[[dt.datetime], models.QuerySet]
    #: Counts, for the dry run, the child rows deleting these rows cascades into.
    cascade: Callable[[models.QuerySet, dt.datetime], int] | None = None
    #: Rewrites the rows in place instead of deleting them; returns how many it rewrote.
    compact: Callable[[models.QuerySet], int] | None = None
    aged: bool = True

    def rows(self, moment: dt.datetime) -> models.QuerySet:
        return self.resolve(moment - dt.timedelta(days=self.days))


def _task_history_days() -> int:
    return max(TASK_ATTEMPT_RETENTION_DAYS, FACTORY_LOOKBACK_DAYS)


def _closed_ticket_non_edges(_cutoff: dt.datetime) -> models.QuerySet:
    return TicketTransition.objects.prunable()


def _private_judgments(cutoff: dt.datetime) -> models.QuerySet:
    return SendAudit.objects.filter(destination__startswith=PRIVATE_JUDGMENT_DESTINATION_PREFIX, created_at__lt=cutoff)


def _task_attempts(tasks: models.QuerySet, moment: dt.datetime) -> int:
    parks = TaskAttempt.objects.prunable_parks(moment - dt.timedelta(days=PARK_ATTEMPT_RETENTION_DAYS))
    return TaskAttempt.objects.filter(task__in=tasks).exclude(pk__in=parks).count()


def _event_children(events: models.QuerySet, _moment: dt.datetime) -> int:
    return sum(child.objects.filter(event__in=events).count() for child in EVENT_CASCADE_CHILDREN)


def _lanes() -> tuple[Lane, ...]:
    history_days = _task_history_days()
    return (
        Lane(PARK_TABLE, PARK_ATTEMPT_RETENTION_DAYS, TaskAttempt.objects.prunable_parks),
        Lane(
            FAILED_TASK_TABLE,
            history_days,
            functools.partial(prunable_tasks, status=Task.Status.FAILED),
            cascade=_task_attempts,
        ),
        Lane(
            COMPLETED_TASK_TABLE,
            history_days,
            functools.partial(prunable_tasks, status=Task.Status.COMPLETED),
            cascade=_task_attempts,
        ),
        Lane(PING_PAYLOAD_TABLE, POST_MORTEM_RETENTION_DAYS, BotPing.compactable, compact=BotPing.compact),
        Lane(
            FORGE_EVENT_TABLE,
            FORGE_EVENT_RETENTION_DAYS,
            IncomingEvent.objects.forge_identity_rows,
            cascade=_event_children,
        ),
        Lane(
            INCOMING_EVENT_TABLE,
            POST_MORTEM_RETENTION_DAYS,
            IncomingEvent.objects.non_identity_prunable_rows,
            cascade=_event_children,
        ),
        Lane(COUNTER_TABLE, COUNTER_RETENTION_DAYS, ForgeIngestCounter.objects.prunable),
        Lane(TRANSITION_TABLE, 0, _closed_ticket_non_edges, aged=False),
        *_slack_lanes(),
        Lane(PRIVATE_JUDGMENT_TABLE, POST_MORTEM_RETENTION_DAYS, _private_judgments),
        Lane(SENT_SUMMARY_TABLE, POST_MORTEM_RETENTION_DAYS, sent_summary_rows, compact=blank_sent_summaries),
    )


def _slack_lanes() -> tuple[Lane, ...]:
    return (
        Lane(PENDING_DM_TABLE, DM_RETENTION_DAYS, pending_rows),
        Lane(DASHBOARD_POST_TABLE, DM_RETENTION_DAYS, dashboard_post_rows),
        Lane(SENT_TEXT_TABLE, SENT_TEXT_RETENTION_DAYS, sent_text_rows, compact=blank_sent_text),
        Lane(SIGNAL_TEXT_TABLE, POST_MORTEM_RETENTION_DAYS, settled_signal_rows, compact=blank_signal_text),
    )


def _plan_lane(lane: Lane, moment: dt.datetime) -> TableRetention:
    rows = lane.rows(moment)
    if lane.compact is not None:
        return TableRetention(lane.table, lane.days, 0, compacted=rows.count(), aged=lane.aged)
    cascaded = lane.cascade(rows, moment) if lane.cascade is not None else 0
    return TableRetention(lane.table, lane.days, rows.count(), cascaded=cascaded, aged=lane.aged)


def _next_batch(rows: models.QuerySet) -> list[int]:
    if rows.model is not Task:
        return list(rows.order_by("pk").values_list("pk", flat=True)[:BATCH_SIZE])
    batch: list[int] = []
    attempts = 0
    sized = rows.annotate(attempt_count=models.Count("attempts")).order_by("pk")
    for pk, attempt_count in sized.values_list("pk", "attempt_count")[:BATCH_SIZE]:
        if batch and attempts + attempt_count > TASK_BATCH_MAX_ATTEMPTS:
            break
        batch.append(pk)
        attempts += attempt_count
    return batch


@dataclasses.dataclass(slots=True)
class _ApplyPass:
    moment: dt.datetime
    budget: int | None
    exhausted: bool = False

    def drain(self, lane: Lane) -> TableRetention:
        acted = cascaded = batches = longest_ms = 0
        while True:
            pending = lane.rows(self.moment)
            if self.budget == 0:
                self.exhausted = self.exhausted or pending.exists()
                break
            batch = _next_batch(pending)
            if not batch:
                break
            with transaction.atomic():
                locked_at = time.monotonic()
                batch_acted, batch_cascaded = self._act(lane, pending.filter(pk__in=batch))
            longest_ms = max(longest_ms, round((time.monotonic() - locked_at) * 1000))
            acted += batch_acted
            cascaded += batch_cascaded
            batches += 1
            if self.budget is not None:
                self.budget -= 1
        compacted = acted if lane.compact is not None else 0
        return TableRetention(
            lane.table,
            lane.days,
            acted - compacted,
            cascaded=cascaded,
            compacted=compacted,
            aged=lane.aged,
            batches=batches,
            max_batch_ms=longest_ms,
        )

    @staticmethod
    def _act(lane: Lane, batch: models.QuerySet) -> tuple[int, int]:
        if lane.compact is not None:
            return lane.compact(batch), 0
        rows = batch.count()
        deleted, _ = batch.delete()
        return rows, deleted - rows


def _task_result_disabled() -> TableRetention:
    return TableRetention(TASK_RESULT_TABLE, TASK_RESULT_RETENTION_DAYS, 0, disabled=True, reason=_NO_RESULT_TABLE)


def _plan_task_result_lane(moment: dt.datetime) -> TableRetention:
    if not task_results_are_stored_in_the_db():
        return _task_result_disabled()
    cutoff = moment - dt.timedelta(days=TASK_RESULT_RETENTION_DAYS)
    return TableRetention(TASK_RESULT_TABLE, TASK_RESULT_RETENTION_DAYS, prunable_task_results(cutoff).count())


def _apply_task_result_lane() -> TableRetention:
    if not task_results_are_stored_in_the_db():
        return _task_result_disabled()
    return TableRetention(
        TASK_RESULT_TABLE,
        TASK_RESULT_RETENTION_DAYS,
        prune_finished_task_results(days=TASK_RESULT_RETENTION_DAYS),
    )


def plan_retention(now: dt.datetime | None = None) -> RetentionPlan:
    """Report what retention WOULD act on, per lane. Read-only."""
    moment = now or timezone.now()
    tables = [_plan_lane(lane, moment) for lane in _lanes()]
    tables.append(_plan_task_result_lane(moment))
    return RetentionPlan(moment, tuple(tables))


def apply_retention(now: dt.datetime | None = None, *, max_batches: int | None = None) -> RetentionPlan:
    """Act on every lane in order, spending at most *max_batches* batches; ``None`` drains everything.

    The ``DBTaskResult`` lane runs on every pass, outside the budget: it is one library DELETE.
    """
    moment = now or timezone.now()
    run = _ApplyPass(moment, max_batches)
    tables = [run.drain(lane) for lane in _lanes()]
    tables.append(_apply_task_result_lane())
    return RetentionPlan(moment, tuple(tables), applied=True, budget_exhausted=run.exhausted)
