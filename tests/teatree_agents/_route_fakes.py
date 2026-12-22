"""Inert registered harnesses and a route-config patch for tests of ordered skill routes."""

import contextlib
from collections.abc import AsyncGenerator
from contextlib import AbstractContextManager
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

import teatree.agents.harness_dispatch as harness_dispatch_mod
from teatree.agents import harness_registry
from teatree.agents.harness_build_context import HarnessBuildContext
from teatree.agents.harness_registry import HarnessCapabilities, HarnessSpec, register_harness
from teatree.agents.skill_routing import clear_route_availability_cache
from teatree.config.agent_spawn import AgentConfig, AgentRouteCandidate
from teatree.core.models import (
    AgentAccountRouteAvailability,
    AgentRouteAvailability,
    AnthropicActivePick,
    AnthropicTokenUsage,
    ConfigSetting,
)
from teatree.core.models.anthropic_token_usage import TokenHealthReading
from tests.teatree_agents._sdk_fake import FakeHarnessSession, success_stream

SECOND_LIKE = "second_like"
CLAUDE_LIKE = "claude_like"
CLAUDE_SDK = "claude_sdk"


def route_holds_exist() -> bool:
    return AgentRouteAvailability.objects.exists() or AgentAccountRouteAvailability.objects.exists()


class CrashingSession(FakeHarnessSession):
    async def query(self, prompt: str) -> None:
        del prompt
        message = "invalid response schema"
        raise RuntimeError(message)


class StubHarness:
    """Opens a session that finishes cleanly, or crashes; the dispatch tests only care which one was built."""

    def __init__(self, capabilities: HarnessCapabilities, session: type[FakeHarnessSession]) -> None:
        self.capabilities = capabilities
        self.session = session

    @contextlib.asynccontextmanager
    async def open(self, options: object) -> AsyncGenerator[FakeHarnessSession]:
        del options
        yield self.session(success_stream({"summary": "done"}))


def failing_session(error: Exception) -> type[FakeHarnessSession]:
    class FailingSession(FakeHarnessSession):
        async def query(self, prompt: str) -> None:
            del prompt
            raise error

    return FailingSession


def scripted_session(messages: list[object]) -> type[FakeHarnessSession]:
    class ScriptedSession(FakeHarnessSession):
        def __init__(self, _ignored: list[object], *, delay: float = 0.0) -> None:
            super().__init__(messages, delay=delay)

    return ScriptedSession


def register_stub_harnesses(
    test: TestCase,
    *names: str,
    sessions: dict[str, type[FakeHarnessSession]] | None = None,
    capabilities: HarnessCapabilities | None = None,
) -> None:
    """Register a stub harness per name for the test's lifetime.

    *sessions* swaps the session a named harness opens (default: one that finishes cleanly); *capabilities* sets
    the flags every stub declares.
    """
    clear_route_availability_cache()
    test.addCleanup(clear_route_availability_cache)
    for name in names:
        declared = capabilities or HarnessCapabilities()
        session = (sessions or {}).get(name, FakeHarnessSession)

        def build(
            _context: HarnessBuildContext,
            caps: HarnessCapabilities = declared,
            session: type[FakeHarnessSession] = session,
        ) -> StubHarness:
            return StubHarness(caps, session)

        register_harness(HarnessSpec(name=name, factory=build, capabilities=declared, allows_provider=False))
        test.addCleanup(harness_registry._REGISTRY.pop, name, None)


def route_config(skill: str, *harnesses: str) -> AgentConfig:
    return AgentConfig(
        skill_models={skill: tuple(AgentRouteCandidate(name, f"{name}-model") for name in harnesses)},
    )


def routed_by(config: AgentConfig) -> AbstractContextManager[object]:
    return patch.object(harness_dispatch_mod, "resolve_agent_config", return_value=config)


def two_healthy_oauth_accounts() -> tuple[str, str]:
    """Two configured, healthy OAuth accounts on the subscription provider, the first the active pick."""
    first, second = "anthropic/first/oauth", "anthropic/second/oauth"
    ConfigSetting.objects.set_value("agent_harness_provider", "subscription_oauth")
    ConfigSetting.objects.set_value("anthropic_oauth_pass_paths", [first, second])
    AnthropicActivePick.objects.set_pick("oauth", "", first)
    for path in (first, second):
        AnthropicTokenUsage.objects.record(
            path,
            TokenHealthReading(
                organization_id="org",
                utilization_5h=0.1,
                utilization_7d=0.1,
                status_5h="allowed",
                status_7d="allowed",
                reset_5h=None,
                reset_7d=None,
            ),
            now=timezone.now(),
        )
    return first, second
