from typing import TYPE_CHECKING

from django.db import models
from django.db.models import Q
from django.utils import timezone

from teatree.core.models.task import Task
from teatree.core.models.ticket import Ticket
from teatree.core.models.worktree import Worktree


class TaskPartManager(models.Manager["TaskPart"]):
    def open_for(self, ticket: Ticket) -> models.QuerySet["TaskPart"]:
        return self.filter(ticket=ticket, integrated_at__isnull=True).select_related("task", "worktree")


class TaskPart(models.Model):
    """One independent slice of a ticket: a coding task that owns some paths and runs in its own checkout."""

    if TYPE_CHECKING:
        task_id: int
        ticket_id: int

    task = models.OneToOneField(Task, on_delete=models.CASCADE, related_name="part")
    ticket = models.ForeignKey(Ticket, on_delete=models.CASCADE, related_name="task_parts")
    name = models.CharField(max_length=64)
    globs = models.JSONField(default=list)
    branch = models.CharField(max_length=255)
    base_sha = models.CharField(max_length=64)
    worktree = models.OneToOneField(Worktree, null=True, blank=True, on_delete=models.SET_NULL, related_name="part")
    integrated_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    objects = TaskPartManager()

    class Meta:
        db_table = "teatree_task_part"
        constraints = (
            models.UniqueConstraint(
                fields=["ticket", "name"],
                condition=Q(integrated_at__isnull=True),
                name="task_part_name_is_unique_while_open",
            ),
        )

    def __str__(self) -> str:
        return f"{self.name} of ticket {self.ticket_id}"

    def waiting_on(self) -> str:
        if self.task.status != Task.Status.COMPLETED:
            return self.task.status
        last_result = self.task.attempts.effective().order_by("-pk").values_list("result", flat=True).first()
        return "the owner's answer" if isinstance(last_result, dict) and last_result.get("needs_user_input") else ""
