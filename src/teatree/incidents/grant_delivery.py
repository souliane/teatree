import datetime as dt
from typing import ClassVar

from django.utils import timezone

from teatree.core.factory.report import Severity
from teatree.core.models import TaskAttempt
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.self_improve.dedup import canonical_key, state_hash
from teatree.loop.self_improve.detectors.base import ActionRung, DetectorReport, DetectorScan
from teatree.ops.models import RunGrantDelivery

WINDOW = dt.timedelta(hours=24)
_ACTION = (
    "Read the task's RunGrantDelivery rows (admin: Run grant deliveries) and the worker log lines beginning "
    "'the bridge refused' for the run's token prefix. Find why the grant did not reach the child "
    "or was lost during the run."
)


class GrantDeliveryIncidentDetector:
    name: ClassVar[str] = "grant_delivery"
    tier: ClassVar[str] = "cheap"
    severity: ClassVar[str] = Severity.ERROR
    max_rung: ClassVar[str] = ActionRung.TICKET
    auto_fix: ClassVar[bool] = False
    always_on: ClassVar[bool] = True

    def detect(self) -> list[DetectorReport]:
        return self.detect_checked().reports

    def detect_checked(self) -> DetectorScan:
        failed = (
            TaskAttempt.objects.effective()
            .filter(error__startswith=RunGrantDelivery.FAILURE_PREFIX, ended_at__gte=timezone.now() - WINDOW)
            .select_related("task")
        )
        return DetectorScan(
            [self._report(attempt) for attempt in {a.task_id: a for a in failed.order_by("pk")}.values()]
        )

    def scan(self) -> list[ScanSignal]:
        return [report.to_signal() for report in self.detect()]

    def _report(self, attempt: TaskAttempt) -> DetectorReport:
        task = attempt.task
        return DetectorReport(
            detector=self.name,
            dedup_key=canonical_key(self.name, f"task:{task.pk}"),
            state_hash=state_hash("grant_missing", str(task.pk)),
            severity=self.severity,
            max_rung=ActionRung.TICKET,
            requested_rung=ActionRung.TICKET,
            summary=f"task {task.pk} ({task.phase}) twice lacked its bridge grant and was failed: {attempt.error}",
            payload={"kind": "grant_missing", "suggested_action": _ACTION},
        )
