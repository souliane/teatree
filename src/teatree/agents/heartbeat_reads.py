"""The database reads a heartbeat makes from its worker thread, each closing that thread's connection."""

from teatree.agents.coordinator_session import deliver_turn_answer, start_queued_turn
from teatree.agents.live_idle import RefusalCheck, RefusalFollowUp
from teatree.agents.runner_stream import HarnessOutcome
from teatree.core.coordinator_turn import another_coordinator_waits, coordinating_turn_ended
from teatree.core.models import Task
from teatree.utils.thread_db import close_thread_db_connections


def checked_closing_connection(check: RefusalCheck, outcome: HarnessOutcome) -> RefusalFollowUp | None:
    try:
        return check(outcome)
    finally:
        close_thread_db_connections()


def delivered_closing_connection(task: Task, turn_text: str, command_id: str) -> bool:
    try:
        return deliver_turn_answer(task, turn_text, command_id)
    finally:
        coordinating_turn_ended.send_robust(sender=Task, task=task)
        close_thread_db_connections()


def started_closing_connection(task: Task, command_id: str) -> None:
    try:
        start_queued_turn(task, command_id)
    finally:
        close_thread_db_connections()


def another_coordinator_waits_closing_connection(task: Task) -> bool:
    try:
        return another_coordinator_waits(task)
    finally:
        close_thread_db_connections()
