"""Shared in-process harness test doubles for the agent runner.

``run_agent`` drives an in-process agent session behind the ``Harness`` seam
(:mod:`teatree.agents.harness`). :class:`FakeHarnessSession` is the session double
— it IS the session surface (``query`` / ``receive_response`` / ``interrupt``),
yielding a canned typed-message stream. Two ways to inject it.

:func:`fake_sdk` patches the SDK boundary INSIDE the default backend
(``teatree.agents.harness.ClaudeSDKClient``), so a run flows through the REAL
:class:`~teatree.agents.harness.ClaudeSdkHarness` — proving the transport is
behaviour-preserving through the seam. :class:`FakeHarness` is a pure ``Harness``
double a test can inject directly (e.g. into ``_drive_with_heartbeat``) to
exercise the seam with no SDK at all.
"""

import asyncio
import contextlib
import json
from collections.abc import AsyncGenerator, AsyncIterator, Generator, Iterable
from pathlib import Path
from typing import Any, ClassVar, Self
from unittest.mock import patch

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    RateLimitEvent,
    ResultMessage,
    SystemMessage,
    TextBlock,
    ToolUseBlock,
)
from claude_agent_sdk.types import (
    AssistantMessageError,
    PreCompactHookInput,
    RateLimitInfo,
    RateLimitStatus,
    RateLimitType,
)

import teatree.agents.harness as harness_mod
import teatree.agents.runner as runner_mod
import teatree.agents.skill_assurance as skill_assurance_mod
import teatree.agents.skill_injection as skill_injection_mod
from teatree.agents.harness_registry import HarnessCapabilities
from teatree.skill_support import index as skill_index


def result_message(**overrides: Any) -> ResultMessage:
    """Build a typed terminal :class:`ResultMessage`.

    Accepts any :class:`ResultMessage` field as a keyword override; the rest
    take healthy-success defaults. The fields tests vary are ``session_id``,
    ``is_error``, ``num_turns``, ``total_cost_usd``, ``usage``, ``model_usage``,
    and ``result``.
    """
    defaults: dict[str, Any] = {
        "subtype": "success",
        "duration_ms": 10,
        "duration_api_ms": 8,
        "is_error": False,
        "num_turns": 1,
        "session_id": "",
        "total_cost_usd": None,
        "usage": None,
        "result": None,
        "model_usage": None,
    }
    return ResultMessage(**{**defaults, **overrides})


class ScriptedResponseClient:
    def __init__(self, messages: list[object]) -> None:
        self.messages = iter(messages)
        self.prompts: list[str] = []
        self.receive_calls = 0

    async def query(self, prompt: str) -> None:
        self.prompts.append(prompt)

    async def receive_response(self) -> AsyncIterator[object]:
        self.receive_calls += 1
        for message in self.messages:
            yield message
            if isinstance(message, ResultMessage):
                return

    async def interrupt(self) -> None:
        return


def pre_compact_input(trigger: str) -> PreCompactHookInput:
    return PreCompactHookInput(
        hook_event_name="PreCompact",
        trigger="auto" if trigger == "auto" else "manual",
        custom_instructions=None,
        session_id="s1",
        transcript_path="",
        cwd="",
    )


def assert_uncompacted(options: ClaudeAgentOptions) -> None:
    assert options.env.get("DISABLE_COMPACT") == "1"
    assert "PreCompact" in (options.hooks or {})


def assistant_text(text: str) -> AssistantMessage:
    return AssistantMessage(content=[TextBlock(text=text)], model="claude-opus-4-8[1m]")


def cli_api_error(text: str, error: AssistantMessageError = "rate_limit") -> AssistantMessage:
    """The message the CLI writes for an API error: the provider's text, marked with its error code."""
    return AssistantMessage(content=[TextBlock(text=text)], model="<synthetic>", error=error)


def rate_limit_event(
    rate_limit_type: RateLimitType | None,
    *,
    status: RateLimitStatus = "rejected",
    overage_status: RateLimitStatus | None = None,
) -> RateLimitEvent:
    """A typed :class:`RateLimitEvent` carrying the SDK's unambiguous window.

    ``status="rejected"`` is the hard-limit-hit signal the classifier acts on.
    """
    return RateLimitEvent(
        rate_limit_info=RateLimitInfo(status=status, rate_limit_type=rate_limit_type, overage_status=overage_status),
        uuid="rl-1",
        session_id="s1",
    )


def assistant_tool_use(name: str = "Read", *, tool_id: str = "t1") -> AssistantMessage:
    """A single tool call, in the vocabulary both harness backends yield."""
    return AssistantMessage(content=[ToolUseBlock(id=tool_id, name=name, input={})], model="claude-opus-4-8[1m]")


def success_stream(result: dict[str, Any], **result_kwargs: Any) -> list[Any]:
    """A canned successful run: one tool call, the JSON result, the terminal message.

    The tool call is not decoration — a run that produced real work necessarily
    reached for a tool, and :mod:`teatree.agents.action_verification` refuses an
    acting phase that emitted none. A stream with only text models an agent that
    answered without looking at anything, which is the shape that gate exists to
    catch; leaving it here would have made every caller assert success against it.
    """
    return [assistant_tool_use(), assistant_text(json.dumps(result)), result_message(**result_kwargs)]


class FakeHarnessSession:
    """The session double — the ``HarnessSession`` surface over a canned stream.

    Records the ``options`` its owning harness was opened with on the class so a
    test can assert what the runner passed (model, cwd, resume).
    """

    last_options: Any = None
    last_prompt: str = ""
    #: Every prompt sent, in order: the first is the brief, a later one an in-session follow-up.
    prompts: ClassVar[list[str]] = []
    streamed_messages = 0

    def __init__(self, messages: Iterable[Any], *, delay: float = 0.0) -> None:
        self._messages = iter(messages)
        self._delay = delay
        self.interrupted = False

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    async def query(self, prompt: str) -> None:
        type(self).last_prompt = prompt
        type(self).prompts.append(prompt)

    async def receive_response(self) -> AsyncIterator[Any]:
        for message in self._messages:
            # Model the real SDK: once ``interrupt()`` lands the server stops
            # streaming, so the consumer never sees the remaining messages. The
            # fake used to drain the whole canned list regardless, so a watchdog
            # test with a long stream paid the full per-message ``delay`` even
            # though the run was interrupted on the first heartbeat tick.
            if self.interrupted:
                return
            if self._delay:
                await asyncio.sleep(self._delay)
            type(self).streamed_messages += 1
            yield message
            if isinstance(message, ResultMessage):
                return

    async def interrupt(self) -> None:
        self.interrupted = True


class FakeHarness:
    """A pure ``Harness`` double — opens a :class:`FakeHarnessSession`.

    Records the options it was opened with so a seam test can assert the driver
    passed the built options straight through to the backend.
    """

    capabilities = HarnessCapabilities()

    def __init__(self, messages: list[Any], *, delay: float = 0.0) -> None:
        self._messages = messages
        self._delay = delay
        self.opened_options: Any = None

    @contextlib.asynccontextmanager
    async def open(self, options: Any) -> AsyncGenerator[FakeHarnessSession]:
        self.opened_options = options
        yield FakeHarnessSession(self._messages, delay=self._delay)


class InterruptibleSession:
    """A session that streams *opening*, keeps working until interrupted, then ends as the SDK does."""

    def __init__(self, opening: list[Any], *, session_id: str) -> None:
        self._opening = opening
        self._session_id = session_id
        self._interrupted = asyncio.Event()
        self.interrupts = 0

    async def query(self, prompt: str) -> None:
        pass

    async def receive_response(self) -> AsyncIterator[Any]:
        for message in self._opening:
            yield message
        await self._interrupted.wait()
        yield result_message(
            session_id=self._session_id,
            subtype="error_during_execution",
            is_error=True,
            num_turns=12,
            usage={"input_tokens": 900, "output_tokens": 300},
        )

    async def interrupt(self) -> None:
        self.interrupts += 1
        self._interrupted.set()


class SteerableTestSession(InterruptibleSession):
    def __init__(self, session_id: str) -> None:
        super().__init__([], session_id=session_id)
        self.texts: list[str] = []

    async def steer(self, text: str, *, input_id: str, wait: float) -> None:
        del input_id, wait
        self.texts.append(text)


class CompactingTestSession(SteerableTestSession):
    """Compacts at once, then ends as soon as anything is restated to it."""

    def __init__(self, session_id: str) -> None:
        super().__init__(session_id)
        self._restated = asyncio.Event()

    async def steer(self, text: str, *, input_id: str, wait: float) -> None:
        await super().steer(text, input_id=input_id, wait=wait)
        self._restated.set()

    async def receive_response(self) -> AsyncIterator[SystemMessage | ResultMessage]:
        yield SystemMessage(subtype="compact_boundary", data={})
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._restated.wait(), timeout=1.0)
        yield result_message(session_id=self._session_id)


class OneSessionHarness:
    """A ``Harness`` double that opens the one *session* it was handed."""

    capabilities = HarnessCapabilities()

    def __init__(self, session: InterruptibleSession) -> None:
        self.session = session

    @staticmethod
    def options() -> ClaudeAgentOptions:
        return ClaudeAgentOptions()

    @contextlib.asynccontextmanager
    async def open(self, _options: Any) -> AsyncGenerator[InterruptibleSession]:
        yield self.session


@contextlib.contextmanager
def installed_harness_skills() -> Generator[None]:
    fixture_skills = Path(__file__).parents[1] / "fixtures" / "agent_skills"
    skill_dirs = [*skill_injection_mod.harness_skills_dirs(), fixture_skills]
    install_roots = [fixture_skills, *skill_index.install_roots()]
    with (
        patch.object(skill_index, "install_roots", return_value=install_roots),
        patch.object(skill_injection_mod, "harness_skills_dirs", return_value=skill_dirs),
        patch.object(skill_assurance_mod, "harness_skills_dirs", return_value=skill_dirs),
    ):
        yield


@contextlib.contextmanager
def fake_sdk(
    messages: Iterable[Any],
    *,
    delay: float = 0.0,
) -> Generator[type[FakeHarnessSession]]:
    """Patch the default backend's SDK boundary.

    The patch target is ``teatree.agents.harness.ClaudeSDKClient`` — the SDK the
    real :class:`~teatree.agents.harness.ClaudeSdkHarness` constructs — so a run
    still resolves and flows through that backend, only the transport is faked.
    """
    FakeHarnessSession.last_options = None
    FakeHarnessSession.last_prompt = ""
    FakeHarnessSession.prompts = []
    FakeHarnessSession.streamed_messages = 0

    def _make_client(*, options: Any = None, **_: object) -> FakeHarnessSession:
        FakeHarnessSession.last_options = options
        return FakeHarnessSession(messages, delay=delay)

    with (
        installed_harness_skills(),
        patch.object(runner_mod.shutil, "which", return_value="/usr/bin/claude"),
        patch.object(harness_mod, "ClaudeSDKClient", _make_client),
    ):
        yield FakeHarnessSession
