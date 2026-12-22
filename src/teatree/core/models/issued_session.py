from collections.abc import Iterable
from typing import TYPE_CHECKING
from uuid import uuid4

from django.db import models
from django.utils import timezone

from teatree.core.models.task import Task


class IssuedSessionManager(models.Manager["IssuedSession"]):
    def issue(self, task: Task) -> str:
        return self.create(session_id=str(uuid4()), task=task).session_id

    def issued_to(self, tasks: Iterable[Task]) -> set[str]:
        return set(self.filter(task__in=list(tasks)).values_list("session_id", flat=True))


class IssuedSession(models.Model):
    """A CLI conversation id the worker chose for a task before its run, the only kind a later run may resume."""

    if TYPE_CHECKING:
        task_id: int

    session_id = models.CharField(max_length=36, unique=True)
    task = models.ForeignKey(Task, on_delete=models.CASCADE, related_name="issued_sessions")
    created_at = models.DateTimeField(default=timezone.now)

    objects = IssuedSessionManager()

    class Meta:
        db_table = "teatree_issued_session"

    def __str__(self) -> str:
        return f"{self.session_id} -> task {self.task_id}"
