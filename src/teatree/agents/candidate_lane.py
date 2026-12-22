"""The lane a route candidate declares, and why an otherwise eligible candidate may not take it."""

from django.utils import timezone

from teatree.agents.credential_policy import outside_the_paid_order
from teatree.agents.harness_build_context import HarnessBuildContext
from teatree.agents.harness_registry import HarnessCapabilities, HarnessRejection
from teatree.agents.provider_lane import lane_available
from teatree.config import AgentHarnessProvider
from teatree.config.agent_spawn import AgentRouteCandidate
from teatree.core.admission.dispatch_lane import dispatch_lane
from teatree.core.models.agent_route_availability import UNAVAILABLE_TTL

PAID_FALLBACK_REQUIRED = "a metered route runs only on the paid order, once no subscription login can serve"


def route_lane(capabilities: HarnessCapabilities, provider: AgentHarnessProvider | None) -> str:
    return dispatch_lane(provider=provider, metered_harness=capabilities.metered_lane)


def declared_lane(capabilities: HarnessCapabilities, candidate: AgentRouteCandidate) -> str:
    """The lane a candidate declares; an installation-wide provider pin is the admin's choice, not its declaration."""
    declared = AgentHarnessProvider.parse(candidate.provider) if candidate.provider else None
    return route_lane(capabilities, declared)


def route_hold(harness: str, reason: str) -> HarnessRejection:
    return HarnessRejection(harness, reason, retry_at=timezone.now() + UNAVAILABLE_TTL, held=True)


def paid_fallback_rejection(harness: str, earlier: list[HarnessRejection]) -> HarnessRejection:
    if any(rejection.retry_at is not None for rejection in earlier):
        return HarnessRejection(harness, PAID_FALLBACK_REQUIRED)
    return route_hold(harness, PAID_FALLBACK_REQUIRED)


def lane_rejection(
    context: HarnessBuildContext,
    candidate: AgentRouteCandidate,
    capabilities: HarnessCapabilities,
    *,
    configured_index: int | None,
    earlier: list[HarnessRejection],
) -> HarnessRejection | None:
    """Why an otherwise eligible candidate may not take its lane; no *configured_index* means the paid order."""
    if (index := configured_index) is not None:
        lane = declared_lane(capabilities, candidate)
        outside = outside_the_paid_order(lane, index=index, settings=context.settings, task=context.task)
        return paid_fallback_rejection(candidate.harness, earlier) if outside else None
    if candidate.provider and not lane_available(candidate.provider, scope=context.overlay):
        return HarnessRejection(candidate.harness, "no usable API key")
    return None
