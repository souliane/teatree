"""A fresh, bounded snapshot of the fleet, read by code and put in front of the coordinating model.

A prompt line cannot make a model look, so code looks first: every coordinating turn
starts with the same data `live list` returns plus the task queue, stamped with the time it was read. A read
that fails is stated with its reason; it is never an empty list.
"""

import datetime as dt
from typing import Protocol

from django.db import DatabaseError
from django.utils import timezone

from teatree.agents.data_fence import clean_line, data_rule, fenced
from teatree.agents.live_client import LiveClient, LiveOfflineError, LiveRefusedError
from teatree.core.models import Task
from teatree.core.models.task_operator_pause import is_operator_paused

MAX_SESSIONS = 20
MAX_TASKS = 30
MAX_TITLE_CHARS = 80
_TASKS_LABEL = "QUEUED TASKS"

SNAPSHOT_RULE_LINES: tuple[str, ...] = (
    "Claims about the fleet must come from that snapshot or from a live call you make this turn,",
    "never from memory: what is running, steerable, paused or pending.",
    "If the snapshot says 'read failed', say that you could not read it and why, and read again with a live call.",
    "Never say nothing is running because a read failed, and never say nothing is running while it lists a session.",
    "Small talk is no exception: never call the factory quiet, busy or fine unless you cite",
    "what the snapshot or a live call from this turn shows.",
)


class _SessionSource(Protocol):
    unreachable: dict[str, str]

    def sessions(self) -> list: ...


def fleet_snapshot_lines(
    *, current_task: int | None = None, client: _SessionSource | None = None, now: dt.datetime | None = None
) -> tuple[str, ...]:
    """The snapshot as brief lines: live sessions, then the pending, claimed and paused tasks."""
    taken = (now or timezone.now()).isoformat(timespec="seconds")
    source = client if client is not None else LiveClient()
    return (
        f"FLEET SNAPSHOT, read by code at {taken}, before this turn (what live list returns, plus the task queue):",
        *_session_lines(source, taken),
        *_task_lines(current_task, taken),
    )


def _session_lines(source: _SessionSource, taken: str) -> list[str]:
    try:
        rows = source.sessions()
    except (LiveOfflineError, LiveRefusedError, OSError, ValueError, KeyError) as exc:
        return [f"Live sessions: snapshot taken at {taken}, read failed: {exc}"]
    lines = [f"Live sessions: {len(rows)}" if rows else "Live sessions: none (read ok)"]
    lines.extend(f"  {_session(row)}" for row in rows[:MAX_SESSIONS])
    if len(rows) > MAX_SESSIONS:
        lines.append(f"  {len(rows) - MAX_SESSIONS} more sessions not listed")
    lines.extend(f"worker {name} did not answer: {why}" for name, why in source.unreachable.items())
    return lines


def _session(row: dict) -> str:
    parts = [f"task {row.get('task')}", f"ticket {row.get('ticket')}"]
    parts.extend(str(row[key]) for key in ("phase", "state") if row.get(key))
    parts.append("steerable yes" if row.get("steerable") else "steerable no")
    parts.extend(str(row[key]) for key in ("harness", "worker") if row.get(key))
    if row.get("elapsed_seconds") is not None:
        parts.append(f"{float(row['elapsed_seconds']):.0f}s")
    if row.get("open_tool"):
        parts.append(f"open tool {row['open_tool']}")
    return " | ".join(parts)


def _task_lines(current_task: int | None, taken: str) -> list[str]:
    try:
        queue = Task.objects.filter(status__in=Task.Status.active()).select_related("ticket").order_by("status", "pk")
        total = queue.count()
        tasks = list(queue[:MAX_TASKS])
        described = [_task(task, current_task) for task in tasks]
    except DatabaseError as exc:
        return [f"Tasks: snapshot taken at {taken}, read failed: {exc}"]
    heading = "Tasks (pending, claimed, paused)"
    if not total:
        return [f"{heading}: none (read ok)"]
    if total > len(tasks):
        described.append(f"{total - len(tasks)} more tasks not listed")
    return [f"{heading}: {total}", fenced(_TASKS_LABEL, "\n".join(described)), data_rule(_TASKS_LABEL)]


def _task(task: Task, current_task: int | None) -> str:
    parts = [f"task {task.pk}", f"ticket {task.ticket_id}", task.phase, str(task.status)]
    if task.pk == current_task:
        parts.append("this turn")
    if is_operator_paused(task):
        parts.append("paused")
    elif task.not_before is not None and task.not_before > timezone.now():
        parts.append(f"parked until {task.not_before.isoformat(timespec='seconds')}")
    if title := clean_line(str((task.ticket.extra or {}).get("issue_title") or ""), MAX_TITLE_CHARS):
        parts.append(f"about: {title}")
    return " | ".join(parts)
