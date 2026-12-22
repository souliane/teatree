"""Persist and resume the conversation for a harness that stores its history in the task ledger."""

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

from django.db import transaction
from pydantic import ValidationError
from pydantic_ai.messages import ModelMessagesTypeAdapter

from teatree.agents.session_lineage import resumable_lineage
from teatree.core.models import LeaseLostError, Task, TaskAttempt
from teatree.core.models.task_claim_identity import locked_run_task
from teatree.core.models.ticket_evidence import TASK_THREADS_KEY

if TYPE_CHECKING:
    from pydantic_ai.messages import ModelMessage


logger = logging.getLogger(__name__)


def persist_parked_thread(
    task: Task, history: "list[ModelMessage]", *, replaces: "ResumedThread | None" = None
) -> None:
    dumped = ModelMessagesTypeAdapter.dump_python(history, mode="json")
    with transaction.atomic():
        ticket = type(task.ticket).objects.select_for_update().get(pk=task.ticket_id)
        keys = (
            [(TASK_THREADS_KEY, str(replaces.ancestor.pk))]
            if replaces is not None and replaces.still_stored_for(task)
            else None
        )
        ticket.merge_extra(merge_into_dicts={TASK_THREADS_KEY: {str(task.pk): dumped}}, pop_keys=keys)
    logger.info("Persisted pydantic_ai thread for task %s (%d messages)", task.pk, len(history))


def retain_run_thread(
    task: Task, thread: "list[ModelMessage] | None", *, replaces: "ResumedThread | None" = None
) -> None:
    """Retain the conversation while the task still carries the claim that produced it."""
    if thread:
        with transaction.atomic():
            if locked_run_task(task, allow_unclaimed=True) is not None:
                persist_parked_thread(task, thread, replaces=replaces)
                if task.session_continuation != Task.SessionContinuation.SELF:
                    task.session_continuation = Task.SessionContinuation.SELF
                    Task.objects.filter(pk=task.pk).update(session_continuation=task.session_continuation)


def release_finished_thread(task: Task, attempt: TaskAttempt | None = None) -> None:
    """Drop *task*'s conversation once it completed without asking for input — nothing will continue it."""
    with transaction.atomic():
        if not Task.objects.select_for_update().filter(pk=task.pk, status=Task.Status.COMPLETED).exists():
            return
        last_attempt = task.attempts.effective().order_by("-pk").first()
        if attempt is not None and last_attempt != attempt:
            return
        if last_attempt is None or not (last_attempt.result or {}).get("needs_user_input"):
            task.ticket.pop_task_thread(int(task.pk))


class UnreadableConversationCheckpointError(ValueError):
    """Dispatch cannot continue a conversation whose checkpoint cannot be decoded."""


@dataclass(frozen=True, slots=True)
class ResumedThread:
    ancestor: Task
    history: "list[ModelMessage]"
    raw: object

    def still_stored_for(self, task: Task) -> bool:
        return self.ancestor.pk != task.pk and _checkpoint(self.ancestor) == (self.raw,)

    @classmethod
    def read_for_run(cls, task: Task) -> "ResumedThread | None":
        with transaction.atomic():
            if locked_run_task(task, allow_unclaimed=True) is None:
                msg = f"lease lost for task {task.pk}: the conversation was not loaded"
                raise LeaseLostError(msg)
            return rehydrate_thread_for_resume(task)


def _checkpoint(source: Task) -> tuple[object] | None:
    return (
        type(source.ticket)
        .objects.filter(pk=source.ticket_id, **{f"extra__{TASK_THREADS_KEY}__has_key": str(source.pk)})
        .values_list(f"extra__{TASK_THREADS_KEY}__{source.pk}")
        .first()
    )


def rehydrate_thread_for_resume(task: Task) -> ResumedThread | None:
    for source in resumable_lineage(task):
        if (checkpoint := _checkpoint(source)) is not None:
            (raw,) = checkpoint
            try:
                return ResumedThread(source, ModelMessagesTypeAdapter.validate_python(raw), raw)
            except ValidationError as exc:
                msg = f"conversation_checkpoint_unreadable: task {source.pk} has unreadable stored history"
                raise UnreadableConversationCheckpointError(msg) from exc
    return None
