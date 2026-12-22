"""Emit pending task signals in admission order for the work a worker can take now."""

from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from django.apps import apps

from teatree.core.admission_priority import ADMISSION_ORDER, admission_priority_annotations
from teatree.loop.scanners.base import ScanSignal

if TYPE_CHECKING:
    from teatree.core.models.task import Task


@dataclass(slots=True)
class PendingTasksScanner:
    """Eligible free-form tasks stay visible for operator triage alongside registered phases."""

    limit: int = 50
    name: str = "pending_tasks"

    def scan(self) -> list[ScanSignal]:
        task_model = cast("type[Task]", apps.get_model("core", "Task"))
        pending = (
            task_model.objects.claimable()
            .filter(task_model.dispatchable_q(include_free_form=True), status=task_model.Status.PENDING)
            .select_related("ticket")
            .annotate(**admission_priority_annotations())
            .order_by(*ADMISSION_ORDER)[: self.limit]
        )
        return [
            ScanSignal(
                kind="pending_task",
                summary=f"Task {task.id} {task.display_subject()} {task.status}",
                payload={
                    "task_id": task.id,
                    "phase": task.phase,
                    "subject": task.display_subject(),
                    "status": task.status,
                    "ticket_id": task.ticket_id,
                    "ticket_role": task.ticket.role,
                },
            )
            for task in pending
        ]
