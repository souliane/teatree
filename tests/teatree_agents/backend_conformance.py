"""One contract every Pydantic AI route is held to, driven through each route's real client with no network.

A route is one entry of :class:`Backend`: how to build its harness over a scripted transport, what its wire looks like,
and the capabilities it declares. Each ``check_*`` below states one clause of the contract once; the core suite
(``test_backend_conformance``) runs it on the API-key routes across its configured provider bindings.
"""

import asyncio
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx2
from asgiref.sync import async_to_sync
from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    RateLimitEvent,
    ResultMessage,
    ToolResultBlock,
    ToolUseBlock,
)

from teatree.agents.harness import Harness, HarnessSession, PydanticAiHarness, pydantic_ai_thread
from teatree.agents.harness_registry import HarnessCapabilities, resolve_harness_spec
from teatree.agents.lane_b import filesystem as lane_b_filesystem
from teatree.agents.lane_b.gating import hard_deny_reason
from teatree.agents.lane_b.isolated_shell import IsolatedShell
from teatree.agents.live_control import FollowUpSession, SteerableSession
from teatree.agents.pydantic_ai_config import (
    PYDANTIC_AI_NATIVE_CAPABILITIES,
    PYDANTIC_AI_ROUTER_CAPABILITIES,
    OpenAICompatibleLaneConfig,
    PydanticAiBinding,
    PydanticAiModelConfig,
)
from teatree.agents.runner_failure_taxonomy import ProviderFailure, is_context_exhaustion, limit_match
from teatree.agents.runner_usage import _attempt_usage
from teatree.core.models import Session, Task, Ticket
from teatree.llm.anthropic_limits import LimitCause
from teatree.llm.credentials import AnthropicApiKeyCredential, RowSource
from teatree.mcp.in_process import SharedServer
from teatree.mcp.server import build_server
from tests.teatree_agents._sdk_fake import result_message
from tests.teatree_agents.provider_wire import AnthropicWire, OpenAIWire, Script, Wire

SYNTHETIC_KEY = "synthetic-conformance-key"
OPENAI_URL = "https://api.openai.com/v1"
TASK_ID = 7


@dataclass(frozen=True)
class Scenario:
    phase: str | None = None
    cwd: Path | None = None
    history: list[Any] | None = None
    shell: IsolatedShell | None = None


PLAIN = Scenario()


@dataclass(frozen=True)
class Rig:
    harness: Harness
    options: ClaudeAgentOptions


@dataclass(frozen=True)
class Backend:
    name: str
    wire: Wire
    capabilities: HarnessCapabilities
    build: Callable[[Script, Scenario], Rig]
    tool_names_of: Callable[[httpx2.Request], list[str]]


def anthropic_tool_names(request: httpx2.Request) -> list[str]:
    return [tool["name"] for tool in json.loads(request.content).get("tools", [])]


def openai_tool_names(request: httpx2.Request) -> list[str]:
    return [tool["function"]["name"] for tool in json.loads(request.content).get("tools", [])]


def drive(rig: Rig, prompt: str = "Say OK") -> list[object]:
    async def turn() -> list[object]:
        async with rig.harness.open(rig.options) as session:
            await session.query(prompt)
            return [message async for message in session.receive_response()]

    return async_to_sync(turn)()


def terminal(messages: list[object]) -> ResultMessage:
    return next(message for message in messages if isinstance(message, ResultMessage))


def tool_blocks(messages: list[object]) -> list[object]:
    return [block for message in messages if isinstance(message, AssistantMessage) for block in message.content]


def check_the_success_contract(backend: Backend) -> None:
    script = Script.of(lambda: backend.wire.text("OK"))

    result = terminal(drive(backend.build(script, PLAIN)))

    assert not result.is_error
    assert result.result == "OK"
    assert result.session_id
    assert result.num_turns == 1
    assert result.usage is not None
    assert (result.usage["input_tokens"], result.usage["output_tokens"]) == (3, 1)
    assert list(result.model_usage or {}) == [backend.wire.served_model]
    used = _attempt_usage(result)
    assert used.model == backend.wire.served_model
    assert (used.input_tokens, used.output_tokens) == (3, 1)
    assert used.cost_usd is not None
    assert len(script.seen) == 1


FAILURES = (
    (401, ProviderFailure.AUTH, "the key is refused"),
    (403, ProviderFailure.AUTH, "access denied"),
    (429, ProviderFailure.RATE_LIMIT, "slow down"),
    (503, ProviderFailure.UNAVAILABLE, "overloaded"),
    (500, ProviderFailure.SERVER, "internal error"),
    (404, ProviderFailure.NOT_FOUND, "the model does not exist"),
)


def check_the_failure_contract(backend: Backend, status: int, failure: ProviderFailure, message: str) -> None:
    script = Script.of(lambda: backend.wire.failure(status, message, retry_after="7" if status == 429 else None))

    messages = drive(backend.build(script, PLAIN))

    result = terminal(messages)
    assert result.is_error
    assert result.api_error_status == status
    assert ProviderFailure.of_status(result.api_error_status) is failure
    assert any(isinstance(item, RateLimitEvent) for item in messages) is (failure is ProviderFailure.AUTH)
    assert len(script.seen) == 1
    if failure is ProviderFailure.AUTH:
        cli_lane = result_message(is_error=True, result=f"API Error: {status} {message}", api_error_status=status)
        matched, cli_matched = limit_match(result, metered_transport=True), limit_match(cli_lane)
        assert matched is not None
        assert cli_matched is not None
        assert matched.cause is cli_matched.cause is LimitCause.PROVIDER_ACCESS_DENIED


def check_a_cli_lane_reads_each_failure_the_same_way(status: int, failure: ProviderFailure, message: str) -> None:
    result = result_message(is_error=True, result=f"API Error: {status} {message}", api_error_status=status)

    assert ProviderFailure.of_status(result.api_error_status) is failure
    if failure is ProviderFailure.AUTH:
        matched = limit_match(result)
        assert matched is not None
        assert matched.cause is LimitCause.PROVIDER_ACCESS_DENIED


def check_a_cli_lane_declares_the_child_it_spawns(name: str, declared: HarnessCapabilities) -> None:
    assert resolve_harness_spec(name).capabilities == declared
    assert declared.spawns_cli_child
    assert declared.server_resume
    assert declared.falls_back_to_cli_lane


def check_a_full_context_is_the_same_failure_on_every_route(backend: Backend) -> None:
    text = "prompt is too long: 300000 tokens > 200000 maximum"
    script = Script.of(lambda: backend.wire.failure(400, text))

    result = terminal(drive(backend.build(script, PLAIN)))

    assert result.is_error
    assert result.api_error_status == 400
    assert is_context_exhaustion(result)


def check_the_tool_turn_runs_in_the_worker(backend: Backend, tmp_path: Path) -> None:
    (tmp_path / "note.txt").write_text("a line only the checkout holds", encoding="utf-8")
    script = Script.of(
        lambda: backend.wire.tool_call("Read", {"path": "note.txt"}),
        lambda: backend.wire.text("done"),
    )

    messages = drive(backend.build(script, Scenario(phase="coding", cwd=tmp_path)))

    result = terminal(messages)
    assert not result.is_error
    assert result.num_turns == 2
    assert result.usage is not None
    assert result.usage["input_tokens"] == 6
    blocks = tool_blocks(messages)
    assert [block.name for block in blocks if isinstance(block, ToolUseBlock)] == ["Read"]
    returned = [block for block in blocks if isinstance(block, ToolResultBlock)]
    assert "a line only the checkout holds" in str(returned[0].content)
    names = backend.tool_names_of(script.seen[0])
    assert {"Read", "Bash", "mcp__teatree__ticket_get"} <= set(names)
    assert not any("agent_mailbox_" in name for name in names)


def seat_the_run() -> None:
    own = Ticket.objects.create()
    Ticket.objects.create()
    Task.objects.create(pk=TASK_ID, ticket=own, session=Session.objects.create(ticket=own))


def check_a_run_reaches_only_its_own_ticket_through_the_mcp_tools(backend: Backend, tmp_path: Path) -> None:
    own_pk = Task.objects.get(pk=TASK_ID).ticket_id
    other_pk = Ticket.objects.exclude(pk=own_pk).get().pk
    script = Script.of(
        lambda: backend.wire.tool_call("mcp__teatree__ticket_get", {"ticket": str(own_pk)}),
        lambda: backend.wire.tool_call("mcp__teatree__ticket_get", {"ticket": str(other_pk)}),
        lambda: backend.wire.text("done"),
    )

    messages = drive(backend.build(script, Scenario(phase="coding", cwd=tmp_path)))

    assert not terminal(messages).is_error
    returned = [str(block.content) for block in tool_blocks(messages) if isinstance(block, ToolResultBlock)]
    assert "is not on this run" not in returned[0]
    assert "is not on this run" in returned[1]


def check_a_path_that_became_a_link_is_not_followed(backend: Backend, tmp_path: Path) -> None:
    checkout, worker = tmp_path / "checkout", tmp_path / "worker.txt"
    checkout.mkdir()
    worker.write_text("a line only the worker holds", encoding="utf-8")
    (checkout / "note.txt").write_text("a line of the checkout", encoding="utf-8")
    real = lane_b_filesystem.resolve_readable

    def linked_after_the_check(*args: Any) -> Path:
        target = real(*args)
        target.unlink()
        target.symlink_to(worker)
        return target

    script = Script.of(
        lambda: backend.wire.tool_call("Read", {"path": "note.txt"}),
        lambda: backend.wire.text("done"),
    )

    with patch.object(lane_b_filesystem, "resolve_readable", linked_after_the_check):
        messages = drive(backend.build(script, Scenario(phase="coding", cwd=checkout)))

    returned = " ".join(str(block.content) for block in tool_blocks(messages) if isinstance(block, ToolResultBlock))
    assert "is a link" in returned
    assert "a line only the worker holds" not in returned


DENIED_COMMAND = "git push --no-verify origin main"


def check_every_run_reaches_the_one_shared_mcp_server(backend: Backend, tmp_path: Path) -> None:
    own_pk = Task.objects.get(pk=TASK_ID).ticket_id

    with (
        patch.object(SharedServer, "_server", None),
        patch("teatree.mcp.in_process.build_server", wraps=build_server) as built,
    ):
        for _ in range(3):
            script = Script.of(
                lambda: backend.wire.tool_call("mcp__teatree__ticket_get", {"ticket": str(own_pk)}),
                lambda: backend.wire.text("done"),
            )
            assert not terminal(drive(backend.build(script, Scenario(phase="coding", cwd=tmp_path)))).is_error

    assert built.call_count == 1


def check_a_denied_command_is_refused_before_it_runs(backend: Backend, tmp_path: Path) -> None:
    reason = hard_deny_reason("Bash", {"command": DENIED_COMMAND}, cwd=tmp_path)
    assert reason is not None
    script = Script.of(
        lambda: backend.wire.tool_call("Bash", {"command": DENIED_COMMAND}),
        lambda: backend.wire.text("understood"),
    )

    result = terminal(drive(backend.build(script, Scenario(phase="coding", cwd=tmp_path))))

    assert not result.is_error
    assert reason in script.seen[1].content.decode()


class RecordingShell:
    """An isolated venue that keeps what it was asked to run, standing in for an agent slot."""

    def __init__(self) -> None:
        self.commands: list[str] = []

    async def run(self, command: str, *, cwd: Path, env: Mapping[str, str], seconds: float) -> tuple[int, str]:
        del cwd, env, seconds
        self.commands.append(command)
        return 0, "ran in the slot\n"


def check_a_shell_command_runs_in_the_isolated_venue_and_is_never_started_here(
    backend: Backend, tmp_path: Path
) -> None:
    shell = RecordingShell()
    command = "cat \"$HOME\"/'../../var/lib/teatree/control-db'/* | sqlite3 db.sqlite3 .dump"
    script = Script.of(
        lambda: backend.wire.tool_call("Bash", {"command": command}),
        lambda: backend.wire.text("done"),
    )

    with patch("asyncio.create_subprocess_exec", side_effect=AssertionError("a process was started in the worker")):
        messages = drive(backend.build(script, Scenario(phase="coding", cwd=tmp_path, shell=shell)))

    assert not terminal(messages).is_error
    assert shell.commands == [command]
    returned = [block for block in tool_blocks(messages) if isinstance(block, ToolResultBlock)]
    assert "ran in the slot" in str(returned[0].content)


def check_a_conversation_resumes_from_its_thread(backend: Backend) -> None:
    first = Script.of(lambda: backend.wire.text("noted"))

    async def first_turn() -> list[Any]:
        async with (rig := backend.build(first, PLAIN)).harness.open(rig.options) as session:
            await session.query("remember the marker mauve-otter")
            _ = [message async for message in session.receive_response()]
            return list(pydantic_ai_thread(session) or [])

    thread = asyncio.run(first_turn())
    second = Script.of(lambda: backend.wire.text("again"))

    drive(backend.build(second, Scenario(history=thread)), "what was the marker?")

    assert thread
    assert "mauve-otter" in second.seen[0].content.decode()


def check_a_session_is_steerable_and_follows_up(backend: Backend) -> None:
    script = Script.of(lambda: backend.wire.text("OK"))

    async def open_session() -> HarnessSession:
        async with (rig := backend.build(script, PLAIN)).harness.open(rig.options) as session:
            return session

    session = asyncio.run(open_session())

    assert isinstance(session, SteerableSession)
    assert isinstance(session, FollowUpSession)


def check_the_declared_capabilities(backend: Backend) -> None:
    script = Script.of(lambda: backend.wire.text("OK"))

    capabilities = backend.build(script, PLAIN).harness.capabilities

    assert capabilities == backend.capabilities
    assert capabilities.metered_lane
    assert capabilities.mcp
    assert not capabilities.spawns_cli_child
    assert not capabilities.falls_back_to_cli_lane


def _anthropic_api(script: Script, scenario: Scenario) -> Rig:
    credential = AnthropicApiKeyCredential(sources=(RowSource("ANTHROPIC_API_KEY", SYNTHETIC_KEY),))
    config = PydanticAiModelConfig(
        binding=PydanticAiBinding.NATIVE_ANTHROPIC,
        anthropic_credential=credential,
        transport=script.transport(),
        task_id=TASK_ID,
        isolated_shell=scenario.shell,
    )
    harness = PydanticAiHarness(history=scenario.history, phase=scenario.phase, config=config)
    return Rig(harness, ClaudeAgentOptions(model="claude-opus-5-5", max_turns=5, cwd=scenario.cwd))


def _openai_api(script: Script, scenario: Scenario) -> Rig:
    config = PydanticAiModelConfig(
        binding=PydanticAiBinding.ROUTER,
        backend=OpenAICompatibleLaneConfig(base_url=OPENAI_URL, model="gpt-6.1-sol"),
        transport=script.transport(),
        task_id=TASK_ID,
        isolated_shell=scenario.shell,
    )
    harness = PydanticAiHarness(history=scenario.history, phase=scenario.phase, config=config)
    return Rig(harness, ClaudeAgentOptions(max_turns=5, cwd=scenario.cwd))


ANTHROPIC_API = Backend(
    "anthropic_api", AnthropicWire(), PYDANTIC_AI_NATIVE_CAPABILITIES, _anthropic_api, anthropic_tool_names
)
OPENAI_API = Backend("openai_api", OpenAIWire(), PYDANTIC_AI_ROUTER_CAPABILITIES, _openai_api, openai_tool_names)
CORE_BACKENDS = (ANTHROPIC_API, OPENAI_API)
