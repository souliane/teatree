"""A route that crashed the same way twice within a hold's length is held for that length."""

from django.utils import timezone

from teatree.agents.harness_dispatch import DispatchHarness
from teatree.agents.skill_routing import QUOTA_AUTH_HOLD, RouteAvailabilityScope, record_route_unavailable
from teatree.config.agent_spawn import AgentRouteCandidate
from teatree.core.modelkit.task_failure_taxonomy import CANDIDATE_FAULT_KINDS, FailureKind
from teatree.core.models import Task, TaskAttempt


def hold_a_route_that_crashed_again(
    task: Task, dispatch: DispatchHarness, attempt: TaskAttempt, scope: RouteAvailabilityScope
) -> None:
    """A route that failed through its own fault the same way twice within a hold's length is held for that length."""
    if attempt.failure_kind not in CANDIDATE_FAULT_KINDS or not attempt.error_fingerprint:
        return
    earlier = TaskAttempt.objects.filter(
        task__phase=task.phase,
        task__ticket__overlay=task.ticket.overlay,
        selected_harness=attempt.selected_harness,
        selected_provider=attempt.selected_provider,
        selected_model=attempt.selected_model,
        failure_kind=attempt.failure_kind,
        error_fingerprint=attempt.error_fingerprint,
        ended_at__gte=timezone.now() - QUOTA_AUTH_HOLD,
    ).exclude(pk=attempt.pk)
    if not earlier.exists():
        return
    label = FailureKind(attempt.failure_kind).label
    record_route_unavailable(
        scope,
        AgentRouteCandidate(dispatch.name, dispatch.model or "", dispatch.availability_provider or None),
        f"crashed twice the same way ({label}, error {attempt.error_fingerprint[:12]})",
        retry_after=QUOTA_AUTH_HOLD,
    )
