"""The ``pydantic_ai`` capability constants advertise only what the lane actually enforces."""

import asyncio
import dataclasses
import json
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import patch

import httpx2
import pytest
from claude_agent_sdk import ClaudeAgentOptions, ResultMessage
from django.test import TestCase
from pydantic_ai.models import override_allow_model_requests

from teatree.agents import harness
from teatree.agents.harness import PydanticAiHarness
from teatree.agents.pydantic_ai_config import (
    LANE_FACTORY,
    PYDANTIC_AI_NATIVE_CAPABILITIES,
    PYDANTIC_AI_ROUTER_CAPABILITIES,
    OpenAICompatibleLaneConfig,
    PydanticAiModelConfig,
    build_openai_compatible_provider,
)
from teatree.agents.pydantic_ai_turn import SessionRun
from teatree.agents.runner_failure_taxonomy import limit_match
from teatree.agents.runner_usage import _attempt_usage
from teatree.llm.anthropic_limits import LimitCause
from teatree.llm.usage_tee import UsageTee

_ORCAROUTER_HEADERS = {"X-OrcaRouter-Include-Cost": "true", "X-OrcaRouter-Session-Id": "t3-{session}"}
_CREDENTIAL_POINTER = "openai_compatible_credential_entry"
_UNLISTED_HEADERS: tuple[dict[str, str], ...] = (
    {"Authorization": "Bearer canary-value"},
    {"XAuthToken": "canary-value"},
    {" X-OrcaRouter-Session-Id": "t3-{session}"},
    {**_ORCAROUTER_HEADERS, "x-lane": "bulk"},
)
_COMPLETION = {
    "id": "c1",
    "object": "chat.completion",
    "created": 1,
    "model": "glm-5.3-flash",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 7, "completion_tokens": 1, "total_tokens": 8, "cost_usd": 0.000114},
}


class TestStructuredOutputCapabilityIsHonest:
    """The lane does NOT enforce a result schema, so neither binding may advertise it.

    Both capability constants claimed ``structured_output=True`` while nothing read the
    flag and the lane only scrapes the last JSON line of agent text. The flag is dead and
    the claim was misleading; both bindings report ``False``.
    """

    def test_router_binding_reports_no_structured_output(self) -> None:
        assert PYDANTIC_AI_ROUTER_CAPABILITIES.structured_output is False

    def test_native_binding_reports_no_structured_output(self) -> None:
        assert PYDANTIC_AI_NATIVE_CAPABILITIES.structured_output is False

    def test_no_agents_code_reads_the_structured_output_capability(self) -> None:
        # Grep-proof that the flag is dead: nothing in the agents package branches on
        # ``capabilities.structured_output`` (the eval judge's ``ResultMessage.structured_output``
        # lives in a different package and is a different concept). The capability is DEFINED
        # with ``structured_output=`` / ``structured_output:``, never read with ``.structured_output``.
        agents_dir = Path(harness.__file__).parent
        offenders = [
            f"{path.relative_to(agents_dir)}:{lineno}: {line.strip()}"
            for path in agents_dir.rglob("*.py")
            for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
            if ".structured_output" in line
        ]
        assert not offenders, f"the structured_output capability is dead — remove these reads: {offenders}"

    def test_config_source_only_mentions_structured_output_to_deny_it(self) -> None:
        # The docstrings were corrected to stop misleading the next reader: every mention of
        # the phrase must be negated ("no schema-enforced structured output"), never a positive
        # capability claim. Scans ALL occurrences, not just the first (the phrase recurs).
        from teatree.agents import pydantic_ai_config

        source = Path(pydantic_ai_config.__file__).read_text(encoding="utf-8")
        phrase = "schema-enforced structured output"
        index = source.find(phrase)
        assert index != -1, "expected the phrase to appear (negated) in the corrected docstrings"
        while index != -1:
            assert source[:index].rstrip().endswith("no"), (
                "the config source positively claims structured output — it must only deny it"
            )
            index = source.find(phrase, index + len(phrase))


class TestOpenAICompatibleProviderCarriesTheRunIdentityAndTheTee(TestCase):
    """The router sees one session per run and reports its cost, which the tee captures off the wire."""

    @pytest.fixture(autouse=True)
    def _backend_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("OPENAI_COMPATIBLE_BASE_URL", "https://api.example.invalid/v1")
        monkeypatch.setenv("OPENAI_COMPATIBLE_API_KEY", "dummy-backend-test-value")

    def _send_one_completion(
        self, config: OpenAICompatibleLaneConfig, tee: UsageTee, sent: list[httpx2.Request] | None = None
    ) -> httpx2.Request:
        provider = build_openai_compatible_provider(config, SessionRun(session_id="run-7", usage_tee=tee))
        sent = [] if sent is None else sent

        def network(request: httpx2.Request) -> httpx2.Response:
            sent.append(request)
            return httpx2.Response(200, json=_COMPLETION, headers={"X-Orca-Resolved-Model": "z-ai/glm-5.3-flash"})

        with patch.object(
            httpx2.AsyncHTTPTransport, "handle_async_request", httpx2.MockTransport(network).handle_async_request
        ):
            asyncio.run(
                provider.client.chat.completions.create(model="m", messages=[{"role": "user", "content": "hi"}])
            )
        [request] = sent
        return request

    def test_configured_headers_ride_every_request_with_the_session_substituted(self) -> None:
        request = self._send_one_completion(
            OpenAICompatibleLaneConfig(lane=LANE_FACTORY, extra_headers=_ORCAROUTER_HEADERS), UsageTee()
        )

        assert request.headers["X-OrcaRouter-Include-Cost"] == "true"
        assert request.headers["X-OrcaRouter-Session-Id"] == "t3-run-7"
        assert request.headers["x-lane"] == "factory"

    def test_an_unlisted_header_is_refused_before_it_can_reach_the_wire(self) -> None:
        sent: list[httpx2.Request] = []
        for headers in _UNLISTED_HEADERS:
            with self.subTest(headers=list(headers)), pytest.raises(ValueError, match=_CREDENTIAL_POINTER):
                self._send_one_completion(
                    OpenAICompatibleLaneConfig(lane=LANE_FACTORY, extra_headers=headers), UsageTee(), sent
                )
        assert sent == []

    def test_replacing_the_headers_on_a_config_is_refused_the_same_way(self) -> None:
        allowed = OpenAICompatibleLaneConfig(lane=LANE_FACTORY, extra_headers=_ORCAROUTER_HEADERS)
        with pytest.raises(ValueError, match=_CREDENTIAL_POINTER):
            dataclasses.replace(allowed, extra_headers={"XAuthToken": "canary-value"})

    def test_mutating_the_dict_passed_in_cannot_put_a_header_on_the_wire(self) -> None:
        passed_in = dict(_ORCAROUTER_HEADERS)
        config = OpenAICompatibleLaneConfig(lane=LANE_FACTORY, extra_headers=passed_in)
        passed_in.update({"Authorization": "Bearer canary-value", "X-Lane": "bulk"})

        request = self._send_one_completion(config, UsageTee())

        assert request.headers["Authorization"] == "Bearer dummy-backend-test-value"
        assert request.headers.get_list("x-lane") == ["factory"]
        assert request.headers["X-OrcaRouter-Session-Id"] == "t3-run-7"

    def test_the_exposed_headers_cannot_be_mutated(self) -> None:
        config = OpenAICompatibleLaneConfig(lane=LANE_FACTORY, extra_headers=dict(_ORCAROUTER_HEADERS))
        exposed = cast("dict[str, str]", config.extra_headers)
        for name in ("XAuthToken", "X-Lane"):
            with self.subTest(name=name), pytest.raises(TypeError):
                exposed[name] = "canary-value"

        request = self._send_one_completion(config, UsageTee())

        assert "XAuthToken" not in request.headers
        assert request.headers.get_list("x-lane") == ["factory"]
        assert request.headers["X-OrcaRouter-Include-Cost"] == "true"

    def test_the_provider_rechecks_the_allowlist_itself(self) -> None:
        unchecked = SimpleNamespace(
            lane=LANE_FACTORY,
            base_url="",
            model=None,
            credential_entry=None,
            extra_headers={**_ORCAROUTER_HEADERS, "XAuthToken": "canary-value", "X-Lane": "bulk"},
        )
        config = cast("OpenAICompatibleLaneConfig", unchecked)

        request = self._send_one_completion(config, UsageTee())

        assert "XAuthToken" not in request.headers
        assert request.headers.get_list("x-lane") == ["factory"]
        assert request.headers["X-OrcaRouter-Include-Cost"] == "true"

    def test_the_tee_on_the_provider_records_what_the_router_billed(self) -> None:
        tee = UsageTee()

        self._send_one_completion(OpenAICompatibleLaneConfig(lane=LANE_FACTORY), tee)

        [billed] = tee.requests
        assert billed.cost_usd == pytest.approx(0.000114)
        assert billed.as_record()["model"] == "z-ai/glm-5.3-flash"

    def test_no_configured_headers_sends_only_the_lane_header(self) -> None:
        request = self._send_one_completion(OpenAICompatibleLaneConfig(lane=LANE_FACTORY), UsageTee())

        assert "X-OrcaRouter-Session-Id" not in request.headers


_BASE_URL = "https://api.openai.com/v1"
_STORE_ENTRY = "factory-user-openai-test--blind"
_STORE_VALUE = "recorded-store-value"
_GPT = "gpt-6.1-sol"
_REPORTED_GPT = f"{_GPT}-2026-11-01"
_PROMPT_TOKENS = 1000
_COMPLETION_TOKENS = 200

_RATE_LIMITED = (
    429,
    {
        "error": {
            "message": f"Rate limit reached for {_GPT} on tokens per min (TPM): Limit 30000. Please try again in 1s.",
            "type": "tokens",
            "param": None,
            "code": "rate_limit_exceeded",
        }
    },
)
_UNAUTHORIZED = (
    401,
    {
        "error": {
            "message": "Incorrect API key provided. You can find your API key at https://platform.openai.com/account/api-keys.",
            "type": "invalid_request_error",
            "param": None,
            "code": "invalid_api_key",
        }
    },
)


def _chunk(**fields: object) -> dict[str, object]:
    return {
        "id": "chatcmpl-1",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": _REPORTED_GPT,
        **fields,
    }


def _completion() -> httpx2.Response:
    usage = {
        "prompt_tokens": _PROMPT_TOKENS,
        "completion_tokens": _COMPLETION_TOKENS,
        "total_tokens": _PROMPT_TOKENS + _COMPLETION_TOKENS,
        "prompt_tokens_details": {"cached_tokens": 0},
    }
    chunks = (
        _chunk(choices=[{"index": 0, "delta": {"role": "assistant", "content": "done"}, "finish_reason": None}]),
        _chunk(choices=[{"index": 0, "delta": {}, "finish_reason": "stop"}]),
        _chunk(choices=[], usage=usage),
    )
    body = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks) + "data: [DONE]\n\n"
    return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=body.encode())


def _refusal(status: int, body: dict[str, object]) -> httpx2.Response:
    return httpx2.Response(status, json=body, headers={"retry-after-ms": "1"})


class TestOpenAIBindingOverRecordedReplies(TestCase):
    @pytest.fixture(autouse=True)
    def _store(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("OPENAI_COMPATIBLE_API_KEY", raising=False)
        monkeypatch.delenv("OPENAI_COMPATIBLE_BASE_URL", raising=False)
        monkeypatch.setattr(
            "teatree.llm.credentials.read_pass", lambda path: _STORE_VALUE if path == _STORE_ENTRY else ""
        )

    @staticmethod
    def _harness() -> PydanticAiHarness:
        backend = OpenAICompatibleLaneConfig(base_url=_BASE_URL, credential_entry=_STORE_ENTRY, model=_GPT)
        return PydanticAiHarness(config=PydanticAiModelConfig(backend=backend))

    @staticmethod
    def _drive(harness: PydanticAiHarness, reply: httpx2.Response) -> tuple[list[httpx2.Request], ResultMessage]:
        sent: list[httpx2.Request] = []

        def network(request: httpx2.Request) -> httpx2.Response:
            sent.append(request)
            return reply

        async def drive() -> list[object]:
            async with harness.open(ClaudeAgentOptions()) as session:
                await session.query("go")
                return [message async for message in session.receive_response()]

        with (
            patch.object(
                httpx2.AsyncHTTPTransport, "handle_async_request", httpx2.MockTransport(network).handle_async_request
            ),
            override_allow_model_requests(allow_model_requests=True),
        ):
            messages = asyncio.run(drive())
        return sent, next(message for message in messages if isinstance(message, ResultMessage))

    def test_a_turn_goes_to_openai_with_the_store_key_and_is_costed_from_its_row(self) -> None:
        sent, terminal = self._drive(self._harness(), _completion())

        [request] = sent
        assert (request.url.host, request.url.path) == ("api.openai.com", "/v1/chat/completions")
        assert request.headers["authorization"] == f"Bearer {_STORE_VALUE}"
        assert json.loads(request.content)["model"] == _GPT
        usage = _attempt_usage(terminal)
        assert (usage.model, usage.input_tokens, usage.output_tokens) == (
            _REPORTED_GPT,
            _PROMPT_TOKENS,
            _COMPLETION_TOKENS,
        )
        assert usage.cost_is_estimated is True
        assert usage.cost_usd == pytest.approx((_PROMPT_TOKENS * 2.0 + _COMPLETION_TOKENS * 10.0) / 1_000_000)

    def test_a_429_is_a_rate_limit_and_a_401_is_a_credential_refusal(self) -> None:
        for (status, body), cause in (
            (_RATE_LIMITED, LimitCause.RATE_LIMIT),
            (_UNAUTHORIZED, LimitCause.PROVIDER_ACCESS_DENIED),
        ):
            with self.subTest(status=status):
                _, terminal = self._drive(self._harness(), _refusal(status, body))

                match = limit_match(terminal, metered_transport=True)
                assert terminal.api_error_status == status
                assert match is not None
                assert match.cause is cause
