"""The provider a dispatch authenticates with: the configured pin where the harness accepts it, else the plans."""

import logging
from typing import TYPE_CHECKING

from teatree.agents.credential_policy import resolve_credential_provider
from teatree.agents.harness_build_context import HarnessBuildContext
from teatree.agents.harness_registry import HarnessSpec, assert_provider_valid_for_harness, valid_providers_for
from teatree.config import AgentHarnessProvider
from teatree.config.agent_spawn import AgentRouteCandidate

if TYPE_CHECKING:
    from teatree.config import UserSettings
    from teatree.core.models import Task

logger = logging.getLogger(__name__)


def provider_under(settings: "UserSettings", name: str, phase: str | None) -> AgentHarnessProvider | None:
    """Resolve the provider that remains valid after a phase/overlay harness flip."""
    provider = settings.agent_harness_provider
    if provider is None or name == settings.agent_harness:
        return provider
    valid = valid_providers_for(name)
    if valid and provider.value not in valid:
        logger.warning(
            "phase=%s runs on agent_harness=%s, under which the configured "
            "agent_harness_provider=%s is not valid; this dispatch drops the Layer-2 pin and "
            "uses the ambient credential (the configured agent_harness=%s is unaffected)",
            phase,
            name,
            provider.value,
            settings.agent_harness,
        )
        return None
    return provider


def route_provider(
    context: HarnessBuildContext,
    candidate: AgentRouteCandidate,
    spec: HarnessSpec,
) -> AgentHarnessProvider | None:
    provider = AgentHarnessProvider.parse(candidate.provider) if candidate.provider else None
    if provider is None and spec.allows_provider and context.settings is not None:
        provider = provider_under(context.settings, candidate.harness, context.phase)
    assert_provider_valid_for_harness(candidate.harness, provider.value if provider is not None else None)
    if spec.allows_provider:
        provider = resolved_provider_for_harness(
            provider, name=candidate.harness, scope=context.overlay, task=context.task
        )
    return provider


def resolved_provider_for_harness(
    configured: AgentHarnessProvider | None, *, name: str, scope: str, task: "Task | None"
) -> AgentHarnessProvider | None:
    valid = valid_providers_for(name)
    subscription_allowed = not valid or AgentHarnessProvider.SUBSCRIPTION_OAUTH.value in valid
    provider = configured
    if subscription_allowed:
        provider = resolve_credential_provider(configured, scope=scope, task=task)
    assert_provider_valid_for_harness(name, provider.value if provider is not None else None)
    return provider
