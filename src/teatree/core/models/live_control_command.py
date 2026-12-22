"""A live control the coordinator's run issued: apart from ``SessionCommand``, which words from outside a run fill."""

from django.db import models


class LiveControlCommand(models.Model):
    issued_by_id: int
    issued_by = models.ForeignKey("core.Task", on_delete=models.CASCADE, related_name="issued_live_controls")
    target_task_pk = models.PositiveBigIntegerField()
    verb = models.CharField(max_length=20)
    text = models.TextField(blank=True, default="")
    command_id = models.CharField(max_length=128, blank=True, default="")
    outcome = models.CharField(max_length=40, blank=True, default="")
    code = models.CharField(max_length=40, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "teatree_live_control_command"

    def __str__(self) -> str:
        return f"{self.verb} task {self.target_task_pk} by task {self.issued_by_id}: {self.outcome or 'unsettled'}"
