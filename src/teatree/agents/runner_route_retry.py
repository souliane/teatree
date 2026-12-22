"""What a failed routed run does next: run again, or park until the refused key may be retried."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from django.utils import timezone

from teatree.agents.credential_policy import PAID_LANE_ROUTE, SignerRefusal
from teatree.agents.harness_dispatch import DispatchHarness
from teatree.agents.pydantic_ai_resume import release_finished_thread
from teatree.agents.runner_preparation import RunPaths
from teatree.agents.runner_route_recording import (
    RouteFailureRecord,
    RouteFallback,
    learn_route_failure,
    park_after_route_failure,
    park_until,
    record_route_failure_attempt,
)
from teatree.core.models import Task, TaskAttempt
from teatree.utils.secrets import AccountPool


@dataclass(frozen=True, slots=True)
class RouteRetry:
    task: Task
    phase: str
    paths: RunPaths
    dispatch: DispatchHarness
    again: Callable[[RouteFallback, RunPaths], TaskAttempt]
    alert: Callable[[TaskAttempt], None]
    account: str = ""
    pool: AccountPool | None = None

    def after(self, record: RouteFailureRecord) -> TaskAttempt:
        attempt = record_route_failure_attempt(self.task, self.dispatch, record)
        if attempt.late_interruption:
            return attempt
        self.alert(attempt)
        side_effects = record.outcome is not None and bool(record.outcome.tool_calls)
        if record.outcome is not None:
            release_finished_thread(self.task, attempt)
        if not side_effects and record.another_login_serves(self.task):
            return self._again(record, attempt)
        moment = timezone.now()
        retry_at = self._spent_key_retry_at(record, moment)
        if retry_at is None:
            if side_effects:
                park_after_route_failure(self.task, self.dispatch, record, phase=self.phase)
                return attempt
        elif side_effects or not record.account or (retry_at > moment and not self.dispatch.has_later_candidate):
            park_until(self.task, retry_at)
            return attempt
        if retry_at is None or not record.account:
            learn_route_failure(self.task, self.dispatch, record, phase=self.phase)
        return self._again(record, attempt)

    def _again(self, record: RouteFailureRecord, attempt: TaskAttempt) -> TaskAttempt:
        return self.again(RouteFallback(record.reason, int(attempt.pk)), self.paths)

    def _spent_key_retry_at(self, record: RouteFailureRecord, moment: datetime) -> datetime | None:
        if (cause := record.key_refusal) is None:
            return None
        refusal = SignerRefusal(self.task, record.lane, record.account, cause, record.pool)
        return refusal.spend(moment=moment, paid=self.dispatch.route_source_skill == PAID_LANE_ROUTE)
