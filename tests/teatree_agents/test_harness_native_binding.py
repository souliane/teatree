"""Native Anthropic Messages-API binding on the pydantic_ai lane.

Acceptance: ``agent_harness_provider=anthropic_api`` under ``agent_harness=pydantic_ai``
selects the NATIVE binding (real ``cache_control`` reachable), one branch in ``_resolve_model``,
and the metered router's own reported cost is passed through when present.
"""

import asyncio
import importlib.util
import json
import os
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import httpx2
import pytest
from claude_agent_sdk import ClaudeAgentOptions
from django.test import TestCase
from pydantic_ai import Agent
from pydantic_ai.models import override_allow_model_requests
from pydantic_ai.models.anthropic import AnthropicModel
from pydantic_ai.models.test import TestModel
from pydantic_ai.providers.anthropic import AnthropicProvider
from pydantic_ai.settings import ModelSettings

from teatree.agents.harness import PydanticAiHarness, resolve_harness
from teatree.agents.harness_dispatch import resolve_dispatch_harness
from teatree.agents.harness_options import HarnessOptions
from teatree.agents.pydantic_ai_config import (
    PYDANTIC_AI_NATIVE_CAPABILITIES,
    NativeAnthropicUnavailableError,
    PydanticAiBinding,
    PydanticAiModelConfig,
    build_model_settings,
    native_anthropic_model_name,
)
from teatree.agents.pydantic_ai_turn import SessionRun, router_reported_cost
from teatree.config import AgentHarness, AgentHarnessProvider
from teatree.config.agent_spawn import AgentConfig, AgentRouteCandidate
from teatree.core.models import ConfigSetting
from teatree.llm.credentials import AnthropicApiKeyCredential, CredentialError
from tests.teatree_agents._route_fakes import routed_by

_ANTHROPIC_INSTALLED = importlib.util.find_spec("anthropic") is not None


class TestBindingSelection(TestCase):
    @pytest.fixture(autouse=True)
    def _isolate(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("T3_AGENT_HARNESS", raising=False)
        monkeypatch.delenv("T3_AGENT_HARNESS_PROVIDER", raising=False)
        monkeypatch.delenv("T3_OVERLAY_NAME", raising=False)

    def test_backend_router_provider_selects_the_router_binding(self) -> None:
        ConfigSetting.objects.set_value("agent_harness", "pydantic_ai")
        ConfigSetting.objects.set_value("agent_harness_provider", "openai_compatible")
        harness = resolve_harness()
        assert isinstance(harness, PydanticAiHarness)
        assert harness.binding is PydanticAiBinding.ROUTER
        assert harness.capabilities.cache_control is False

    def test_anthropic_api_provider_selects_the_native_binding(self) -> None:
        ConfigSetting.objects.set_value("agent_harness", "pydantic_ai")
        ConfigSetting.objects.set_value("agent_harness_provider", "anthropic_api")
        harness = resolve_harness()
        assert isinstance(harness, PydanticAiHarness)
        assert harness.binding is PydanticAiBinding.NATIVE_ANTHROPIC
        assert harness.capabilities == PYDANTIC_AI_NATIVE_CAPABILITIES
        assert harness.capabilities.cache_control is True

    def test_a_route_naming_anthropic_api_builds_the_native_binding_under_another_global_provider(self) -> None:
        ConfigSetting.objects.set_value("agent_harness_provider", "api_key")
        route = AgentRouteCandidate("pydantic_ai", "claude-opus-5-5", provider="anthropic_api")

        with (
            routed_by(AgentConfig(skill_models={"code": (route,)})),
            patch.dict(os.environ, {"ANTHROPIC_API_KEY": "k"}),
        ):
            dispatch = resolve_dispatch_harness(phase="coding", skills=["code"])

        assert isinstance(dispatch.harness, PydanticAiHarness)
        assert dispatch.provider is AgentHarnessProvider.ANTHROPIC_API
        assert dispatch.harness.binding is PydanticAiBinding.NATIVE_ANTHROPIC

    def test_a_route_naming_the_openai_endpoint_builds_the_router_binding_when_its_key_resolves(self) -> None:
        ConfigSetting.objects.set_value("agent_harness_provider", "api_key")
        ConfigSetting.objects.set_value("openai_compatible_base_url", "https://api.openai.com/v1")
        route = AgentRouteCandidate("pydantic_ai", "gpt-6-luna", provider="openai_compatible")

        with (
            routed_by(AgentConfig(skill_models={"code": (route,)})),
            patch.dict(os.environ, {"OPENAI_COMPATIBLE_API_KEY": "k"}),
        ):
            dispatch = resolve_dispatch_harness(phase="coding", skills=["code"])

        assert isinstance(dispatch.harness, PydanticAiHarness)
        assert dispatch.provider is AgentHarnessProvider.OPENAI_COMPATIBLE
        assert dispatch.harness.binding is PydanticAiBinding.ROUTER


class TestNativeBindingCredentialRouting(TestCase):
    """The native binding must ride the ROUTED per-account credential, not a bare one.

    The regression: the factory built the binding but left the credential unrouted, so
    ``resolve_native_anthropic_model`` constructed a bare ``AnthropicApiKeyCredential``.
    That credential has NO built-in ``pass`` path, so with ``ANTHROPIC_API_KEY`` unset (the
    headless worker's environment) the ``pass`` source was skipped entirely and EVERY
    dispatch died on "no ANTHROPIC_API_KEY credential available" while the account
    configured in ``anthropic_api_key_pass_paths`` sat readable in the store.
    """

    _ACCOUNT = "anthropic/routed-account/api-key"

    @pytest.fixture(autouse=True)
    def _isolate(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("T3_AGENT_HARNESS", raising=False)
        monkeypatch.delenv("T3_AGENT_HARNESS_PROVIDER", raising=False)
        monkeypatch.delenv("T3_OVERLAY_NAME", raising=False)
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

    def _resolve_native_harness(self) -> PydanticAiHarness:
        ConfigSetting.objects.set_value("agent_harness", "pydantic_ai")
        ConfigSetting.objects.set_value("agent_harness_provider", "anthropic_api")
        ConfigSetting.objects.set_value("anthropic_api_key_pass_paths", [self._ACCOUNT])
        harness = resolve_harness()
        assert isinstance(harness, PydanticAiHarness)
        return harness

    def test_factory_routes_the_configured_pass_account_onto_the_native_binding(self) -> None:
        # Only the store is stubbed: ``PassPathSelector.select`` performs no network I/O — it
        # rules an account out only on a FRESH stored exhausted verdict — so the REAL
        # selector routes the configured account here, and the assertion below covers
        # the whole factory → selector → credential chain rather than a stubbed slice.
        with patch("teatree.llm.credentials.read_pass", return_value="sk-from-the-store"):
            harness = self._resolve_native_harness()
        credential = harness._anthropic_credential
        assert credential is not None, "the native binding was built with an UNROUTED credential"
        assert credential._effective_spec().pass_path == self._ACCOUNT

    def test_router_binding_is_not_charged_an_anthropic_account_lookup(self) -> None:
        ConfigSetting.objects.set_value("agent_harness", "pydantic_ai")
        ConfigSetting.objects.set_value("agent_harness_provider", "openai_compatible")
        harness = resolve_harness()
        assert isinstance(harness, PydanticAiHarness)
        assert harness._anthropic_credential is None

    def test_routed_credential_resolves_from_the_store_with_no_env_var(self) -> None:
        # End of the chain: with ANTHROPIC_API_KEY absent, the routed credential still
        # yields a key because its pass_path override makes the store source reachable.
        # A bare AnthropicApiKeyCredential() in the same conditions raises.
        with patch("teatree.llm.credentials.read_pass", return_value="sk-from-the-store") as read:
            with patch("teatree.credential_config.PassPathSelector.select", return_value=self._ACCOUNT):
                harness = self._resolve_native_harness()
            assert harness._anthropic_credential is not None
            assert harness._anthropic_credential.resolve() == "sk-from-the-store"
        read.assert_called_once_with(self._ACCOUNT)

        with pytest.raises(CredentialError, match="no ANTHROPIC_API_KEY credential available"):
            AnthropicApiKeyCredential().resolve()


class TestProviderConstraintTable:
    def test_anthropic_api_is_valid_under_pydantic_ai(self) -> None:
        valid = AgentHarnessProvider.valid_for(AgentHarness.PYDANTIC_AI)
        assert AgentHarnessProvider.ANTHROPIC_API in valid

    def test_anthropic_api_is_not_valid_under_claude_sdk(self) -> None:
        valid = AgentHarnessProvider.valid_for(AgentHarness.CLAUDE_SDK)
        assert AgentHarnessProvider.ANTHROPIC_API not in valid


class TestNativeModelResolution:
    @pytest.mark.skipif(_ANTHROPIC_INSTALLED, reason="anthropic extra present — see the constructs test")
    def test_native_branch_fails_loud_when_the_optional_extra_is_absent(self) -> None:
        # `pydantic-ai-slim[anthropic]` is an OPTIONAL extra; when absent the ONE native branch
        # (not the OpenAI router client) fails LOUD with the install hint rather than silently.
        harness = PydanticAiHarness(config=PydanticAiModelConfig(binding=PydanticAiBinding.NATIVE_ANTHROPIC))
        options = HarnessOptions(model="claude-opus-4-8")
        with (
            patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-test"}, clear=False),
            pytest.raises(NativeAnthropicUnavailableError, match="anthropic"),
        ):
            harness._resolve_model(options, SessionRun.start())

    @pytest.mark.skipif(not _ANTHROPIC_INSTALLED, reason="anthropic extra absent — see the fails-loud test")
    def test_native_branch_constructs_the_anthropic_model_when_the_extra_is_present(self) -> None:
        harness = PydanticAiHarness(config=PydanticAiModelConfig(binding=PydanticAiBinding.NATIVE_ANTHROPIC))
        options = HarnessOptions(model="claude-opus-4-8")
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-test"}, clear=False):
            model = harness._resolve_model(options, SessionRun.start())
        # The native Anthropic model, NOT the OpenAI-compatible router model.
        assert "anthropic" in type(model).__module__.lower()

    def test_injected_model_short_circuits_before_the_native_branch(self) -> None:
        injected = TestModel()
        harness = PydanticAiHarness(
            model=injected, config=PydanticAiModelConfig(binding=PydanticAiBinding.NATIVE_ANTHROPIC)
        )
        assert harness._resolve_model(HarnessOptions(), SessionRun.start()) is injected


class TestNativeModelNameFallback:
    """AH-4: the unpinned native-Anthropic fallback must be a valid Anthropic model id."""

    def test_unpinned_fallback_is_a_concrete_anthropic_id_not_a_router_handle(self) -> None:
        # The bug: an unpinned dispatch resolved through resolve_pydantic_ai_model, which
        # returns an ``vendor/…`` router handle — invalid on the direct Anthropic API.
        name = native_anthropic_model_name(HarnessOptions())
        assert "/" not in name  # NOT a provider-prefixed router handle (vendor/some-model)
        assert name.startswith("claude-")  # a concrete Claude dash-form id, valid on the Messages API

    def test_explicit_pin_passes_through_unchanged(self) -> None:
        assert native_anthropic_model_name(HarnessOptions(model="claude-opus-4-8")) == "claude-opus-4-8"


class TestBindingSpecificEffortSettings:
    """The reasoning effort must ride the key the SELECTED binding's model actually reads.

    pydantic_ai namespaces model settings per provider and silently ignores a foreign
    key, so the OpenAI-shaped ``openai_reasoning_effort`` handed to the native Anthropic
    binding dropped the whole effort axis with no error. The vocabularies differ too:
    the router scale carries ``minimal``, which the Anthropic Messages API rejects, and
    an explicitly-set ``anthropic_effort`` is passed straight to the wire unmapped.
    """

    # ``build_model_settings`` reads only ``model.profile`` and ``model.model_name``, so the binding shape is
    # provable without constructing a real AnthropicModel — keeping this hermetic and
    # free of the optional ``anthropic`` extra. The real-model construction is covered
    # by ``TestNativeBindingConstruction``.
    _XHIGH = SimpleNamespace(model_name="native-model", profile={"anthropic_supports_xhigh_effort": True})
    _NO_XHIGH = SimpleNamespace(model_name="native-model", profile={"anthropic_supports_xhigh_effort": False})

    def test_router_binding_uses_the_openai_effort_key(self) -> None:
        settings = build_model_settings(TestModel(), "high", binding=PydanticAiBinding.ROUTER, max_tokens=None)
        assert settings == {"openai_reasoning_effort": "high"}

    def test_native_binding_uses_the_anthropic_effort_key(self) -> None:
        settings = build_model_settings(
            self._XHIGH, "high", binding=PydanticAiBinding.NATIVE_ANTHROPIC, max_tokens=None
        )
        # The regression: NOT ``openai_reasoning_effort``, which AnthropicModel ignores.
        assert settings == {"anthropic_effort": "high", "cache": "5m", "anthropic_cache_diagnostics": True}

    def test_a_haiku_before_5_5_gets_no_effort(self) -> None:
        haiku = SimpleNamespace(model_name="claude-haiku-4-5", profile={})
        settings = build_model_settings(haiku, "high", binding=PydanticAiBinding.NATIVE_ANTHROPIC, max_tokens=None)
        assert settings == {"cache": "5m", "anthropic_cache_diagnostics": True}

    def test_native_binding_maps_minimal_onto_the_anthropic_vocabulary(self) -> None:
        # ``minimal`` is router-scale only; sent verbatim the Messages API 400s.
        settings = build_model_settings(
            self._XHIGH, "minimal", binding=PydanticAiBinding.NATIVE_ANTHROPIC, max_tokens=None
        )
        assert settings == {"anthropic_effort": "low", "cache": "5m", "anthropic_cache_diagnostics": True}

    def test_native_binding_downgrades_xhigh_when_the_model_lacks_it(self) -> None:
        assert build_model_settings(
            self._XHIGH, "xhigh", binding=PydanticAiBinding.NATIVE_ANTHROPIC, max_tokens=None
        ) == {"anthropic_effort": "xhigh", "cache": "5m", "anthropic_cache_diagnostics": True}
        assert build_model_settings(
            self._NO_XHIGH, "xhigh", binding=PydanticAiBinding.NATIVE_ANTHROPIC, max_tokens=None
        ) == {"anthropic_effort": "max", "cache": "5m", "anthropic_cache_diagnostics": True}

    def test_absent_effort_keeps_native_cache_settings(self) -> None:
        assert build_model_settings(TestModel(), None, binding=PydanticAiBinding.ROUTER, max_tokens=None) is None
        assert build_model_settings(self._XHIGH, None, binding=PydanticAiBinding.NATIVE_ANTHROPIC, max_tokens=None) == {
            "cache": "5m",
            "anthropic_cache_diagnostics": True,
        }


class TestMaxTokensSetting:
    """``max_tokens`` is a base ``ModelSettings`` key that must reach BOTH bindings.

    pydantic_ai's Anthropic binding defaults to 4096, which truncates a long result
    envelope mid-JSON; the configured ceiling must ride every request on both the router
    and the native binding, and merge cleanly with the binding-specific reasoning effort.
    """

    _XHIGH = SimpleNamespace(model_name="native-model", profile={"anthropic_supports_xhigh_effort": True})

    def test_router_binding_carries_max_tokens_without_effort(self) -> None:
        settings = build_model_settings(TestModel(), None, binding=PydanticAiBinding.ROUTER, max_tokens=16384)
        assert settings == {"max_tokens": 16384}

    def test_native_binding_carries_max_tokens_without_effort(self) -> None:
        settings = build_model_settings(self._XHIGH, None, binding=PydanticAiBinding.NATIVE_ANTHROPIC, max_tokens=16384)
        assert settings == {"max_tokens": 16384, "cache": "5m", "anthropic_cache_diagnostics": True}

    def test_router_binding_merges_max_tokens_with_the_effort_key(self) -> None:
        settings = build_model_settings(TestModel(), "high", binding=PydanticAiBinding.ROUTER, max_tokens=8192)
        assert settings == {"max_tokens": 8192, "openai_reasoning_effort": "high"}

    def test_native_binding_merges_max_tokens_with_the_effort_key(self) -> None:
        settings = build_model_settings(
            self._XHIGH, "high", binding=PydanticAiBinding.NATIVE_ANTHROPIC, max_tokens=8192
        )
        assert settings == {
            "max_tokens": 8192,
            "anthropic_effort": "high",
            "cache": "5m",
            "anthropic_cache_diagnostics": True,
        }

    def test_zero_or_none_max_tokens_adds_no_ceiling(self) -> None:
        assert build_model_settings(TestModel(), None, binding=PydanticAiBinding.ROUTER, max_tokens=0) is None
        assert build_model_settings(TestModel(), None, binding=PydanticAiBinding.ROUTER, max_tokens=None) is None


def test_native_cache_settings_reach_two_anthropic_requests() -> None:
    sent: list[dict[str, Any]] = []

    def network(request: httpx2.Request) -> httpx2.Response:
        sent.append(json.loads(request.content))
        return httpx2.Response(
            200,
            json={
                "id": f"msg_{len(sent)}",
                "type": "message",
                "role": "assistant",
                "model": "claude-sonnet-5-5",
                "content": [{"type": "text", "text": "done"}],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {"input_tokens": 600, "output_tokens": 2},
            },
        )

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(network))
    model = AnthropicModel("claude-sonnet-5-5", provider=AnthropicProvider(api_key="offline", http_client=client))
    settings = build_model_settings(model, None, binding=PydanticAiBinding.NATIVE_ANTHROPIC, max_tokens=32)
    agent: Agent[None, str] = Agent(model, system_prompt="stable instructions", model_settings=settings)

    @agent.tool_plain
    def lookup(query: str) -> str:
        return query

    async def send_two_turns() -> None:
        first = await agent.run("first")
        await agent.run("second", message_history=first.all_messages())

    with override_allow_model_requests(allow_model_requests=True):
        asyncio.run(send_two_turns())

    assert len(sent) == 2
    for payload in sent:
        assert payload["cache_control"] == {"type": "ephemeral", "ttl": "5m"}
        assert payload["tools"][0]["cache_control"] == {"type": "ephemeral", "ttl": "5m"}
        assert payload["system"][-1]["cache_control"] == {"type": "ephemeral", "ttl": "5m"}
        explicit = sum("cache_control" in tool for tool in payload["tools"]) + sum(
            "cache_control" in block for block in payload["system"]
        )
        assert explicit + 1 <= 4
    assert sent[0]["diagnostics"] == {"previous_message_id": None}
    assert sent[1]["diagnostics"] == {"previous_message_id": "msg_1"}


def test_native_harness_passes_cache_settings_to_agent() -> None:
    harness = PydanticAiHarness(
        model=TestModel(), config=PydanticAiModelConfig(binding=PydanticAiBinding.NATIVE_ANTHROPIC)
    )

    async def settings_on_open() -> ModelSettings | None:
        async with harness.open(ClaudeAgentOptions()) as session:
            return session._agent.model_settings

    settings = asyncio.run(settings_on_open())
    assert settings is not None
    assert settings["cache"] == "5m"
    assert dict(settings)["anthropic_cache_diagnostics"] is True


class TestRouterReportedCost:
    def test_reads_a_cost_key_from_run_usage_details(self) -> None:
        assert router_reported_cost(SimpleNamespace(details={"cost": 0.37})) == pytest.approx(0.37)

    def test_none_when_no_details(self) -> None:
        assert router_reported_cost(SimpleNamespace(details=None)) is None
        assert router_reported_cost(object()) is None

    def test_ignores_a_bool_or_negative_value(self) -> None:
        assert router_reported_cost(SimpleNamespace(details={"cost": True, "total_cost": -1})) is None
