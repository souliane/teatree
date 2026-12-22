from dataclasses import asdict
from datetime import timedelta
from typing import TYPE_CHECKING

from django.db import models
from django.utils import timezone

if TYPE_CHECKING:
    from teatree.brief_fencing.untrusted_text import FencedRun
    from teatree.core.models import Task, Ticket


class AgentRunProvenanceManager(models.Manager["AgentRunProvenance"]):
    RETENTION = timedelta(days=30)

    def record_brief(self, task: "Task", run: "FencedRun") -> "AgentRunProvenance":
        self.filter(recorded_at__lt=timezone.now() - self.RETENTION, canary_at__isnull=True).delete()
        return self.create(task=task, run_token=run.token, brief=[asdict(record) for record in run.records])

    def for_ticket(self, ticket: "Ticket", limit: int) -> list["AgentRunProvenance"]:
        return list(self.filter(task__ticket=ticket).order_by("-pk")[:limit])

    def _latest_or_new(self, task: "Task") -> "AgentRunProvenance":
        return self.filter(task=task).order_by("-pk").first() or self.create(task=task, run_token="")

    def mark_canary(self, task: "Task") -> bool:
        """Whether this call is the first to stamp the touch on the dispatch."""
        row = self._latest_or_new(task)
        first = row.canary_at is None
        if first:
            row.canary_at = timezone.now()
            row.save(update_fields=["canary_at"])
        return first


class AgentRunProvenance(models.Model):
    """What one dispatch's brief fenced, and whether the run touched the decoy credential."""

    task = models.ForeignKey("core.Task", on_delete=models.CASCADE, related_name="run_provenance")
    task_id: int
    run_token = models.CharField(max_length=32)
    recorded_at = models.DateTimeField(auto_now_add=True, db_index=True)
    brief = models.JSONField(default=list)
    canary_at = models.DateTimeField(null=True, blank=True)

    objects = AgentRunProvenanceManager()

    def __str__(self) -> str:
        return f"task {self.task_id} run {self.run_token}"
