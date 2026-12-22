"""One shared ``run_one_shot`` seam for cheap, single-turn aux LLM calls.

Slack replies, ticket descriptions, dream distillation and eval synthesis share a helper that:

*   resolves the abstract TIER to a concrete model id
    (:func:`~teatree.agents.model_tiering.resolve_tier`), so a swapped tier-model
    DB row reaches the call; and
*   routes the turn through the provider-agnostic harness seam
    (:func:`~teatree.agents.harness.resolve_harness`), so the SAME clean-room
    turn runs on ``claude_sdk`` or ``pydantic_ai`` with no code edit.

The turn is CLEAN-ROOM: an empty ``setting_sources`` and empty ``settings`` (no
hooks), no tools, and a single ``max_turns`` so the model answers from the
supplied prompt alone — the developer's personal context never biases the
result, and the model cannot run a tool or read code. A spawned ``claude`` child
authenticates as the configured ``agent_harness_provider`` says
(:func:`~teatree.agents._runner_env.system_child_env`, the resolution every other
system pass uses), never as whatever login the process happens to hold.

:func:`run_one_shot_strict` raises :class:`OneShotError` for a turn that ran and failed:
a missing ``claude`` binary, a timeout, an SDK/provider error, or a result the CLI flagged
as an error (its own "Not logged in" text arrives as ordinary assistant text, so the flag is
the only signal). The exception carries the error class and one reason code from a closed set,
never the text the child produced, which may hold anything it was handed.
:func:`run_one_shot` logs it and degrades to ``None`` so a best-effort aux turn never breaks
its caller.

A refused credential RAISES :class:`~teatree.llm.credentials.CredentialError`
instead of degrading — a misrouted endpoint or a missing metered key is an
operator misconfiguration that must surface, not a turn that silently answered
``None`` and stranded every caller on its fallback forever with nothing naming
the cause. TWO refusal paths raise: the ambient base-URL guard, checked while
building the options before the turn is attempted; and a credential the
``pydantic_ai`` lane resolves LAZILY inside ``harness.open()`` (the the OpenAI-compatible backend
key or the native Anthropic key), which sits INSIDE the degrade-to-``None`` try and
so is re-raised explicitly ahead of the blanket handler.
"""

import asyncio
import logging
import time
from contextlib import nullcontext

from claude_agent_sdk import AssistantMessage, ClaudeAgentOptions, ResultMessage, TextBlock

from teatree.agents._runner_env import ChildEnvResolver, system_child_env
from teatree.agents.agent_seat import worker_turn_seat
from teatree.agents.compaction_guard import with_compaction_off
from teatree.agents.harness import Harness, resolve_harness
from teatree.agents.model_tiering import resolve_tier
from teatree.agents.one_shot_spec import OneShotSpec
from teatree.core import overlay_loader
from teatree.llm.credentials import CredentialError, reject_ambient_base_url_redirect

logger = logging.getLogger(__name__)

# The empty-hooks ``settings`` blob that, with ``setting_sources=[]``, keeps the
# clean-room turn from picking up the developer's hooks/personal context.
_EMPTY_HOOKS = '{"hooks":{}}'

_ERROR_RESULT = "error_result"
_UNKNOWN = "unknown"
#: Reason codes and the lowercase substrings that select them; the first match wins, nothing else is kept.
_REASON_CODES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("not_logged_in", ("not logged in", "/login", "invalid api key", "authentication")),
    ("rate_limited", ("rate limit", "rate_limit", "usage limit", "too many requests")),
    ("overloaded", ("overloaded", "service unavailable", "capacity")),
    ("invalid_request", ("invalid_request", "invalid request", "prompt is too long", "context length")),
    ("timeout", ("timed out", "timeout")),
)


def _reason_code(kind: str, text: str) -> str:
    """The one code from the closed set that *kind* and *text* point to; the text itself is never kept."""
    haystack = f"{kind} {text}".lower()
    return next((code for code, needles in _REASON_CODES if any(needle in haystack for needle in needles)), _UNKNOWN)


class OneShotError(RuntimeError):
    """A turn that ran and failed: *kind* is the error class or CLI error code, *code* a reason from a closed set."""

    def __init__(self, kind: str, code: str) -> None:
        super().__init__(kind, code)
        self.kind = kind
        self.code = code

    def __str__(self) -> str:
        return f"{self.kind}: {self.code}"


class _OneShotTimeoutError(OneShotError, TimeoutError):
    """The wall-clock deadline expired before the turn finished."""


def _clean_room_options(spec: OneShotSpec, child_env: dict[str, str] | None = None) -> ClaudeAgentOptions:
    """The clean-room :class:`ClaudeAgentOptions` for *spec* — tier-resolved, no tools.

    ``model`` is the tier resolved to a concrete id, so an ``agent_tier_models``
    DB row reaches the turn. ``setting_sources=[]`` + ``settings`` (empty hooks) +
    ``strict_mcp_config`` keep the run virgin; an empty ``tools`` allowlist and a
    single ``max_turns`` bound it to one context-free answer. Its one SDK hook is the
    compaction tripwire every factory-headless run carries.

    *child_env* is the credential env the configured provider resolves for a ``claude``
    child; without one the child inherits the ambient auth state.
    """
    standing_line = spec.standing_line
    if standing_line is None:
        standing_line = next(
            (
                overlay.untrusted_text.standing_line
                for overlay in overlay_loader.get_all_overlays().values()
                if overlay.untrusted_text
            ),
            "",
        )
    return with_compaction_off(
        ClaudeAgentOptions(
            model=resolve_tier(spec.tier),
            system_prompt=f"{standing_line}\n\n{spec.system_prompt}" if standing_line else spec.system_prompt,
            extra_args={} if spec.persist_session else {"no-session-persistence": None},
            setting_sources=[],
            settings=_EMPTY_HOOKS,
            strict_mcp_config=True,
            tools=[],
            max_turns=spec.max_turns,
            max_buffer_size=32 * 1024 * 1024,
            env=child_env or {},
        )
    )


async def _run_turn(harness: Harness, options: ClaudeAgentOptions, prompt: str, *, timeout_seconds: float) -> str:
    """Drive ONE turn through the harness seam and return the concatenated assistant text.

    The CLI reports its own errors ("Not logged in") as ordinary assistant text, so the
    assistant message's error code and the result's error flag decide, never the text.
    """

    async def _collect() -> str:
        parts: list[str] = []
        error_kind = ""
        error_text = ""
        async with harness.open(options) as session:
            await session.query(prompt)
            async for message in session.receive_response():
                if isinstance(message, AssistantMessage):
                    parts.extend(block.text for block in message.content if isinstance(block, TextBlock))
                    error_kind = error_kind or (message.error or "")
                elif isinstance(message, ResultMessage) and message.is_error:
                    error_kind = error_kind or _ERROR_RESULT
                    error_text = message.result or ""
        if error_kind:
            raise OneShotError(error_kind, _reason_code(error_kind, error_text or "".join(parts)))
        return "".join(parts)

    return await asyncio.wait_for(_collect(), timeout=timeout_seconds)


def _run_checked(resolved: Harness, spec: OneShotSpec, prompt: str, child_env: ChildEnvResolver | None) -> str | None:
    """Run the turn under its seat and deadline."""
    spawns = resolved.capabilities.spawns_cli_child
    env = (child_env or system_child_env)() if spawns else None
    options = _clean_room_options(spec, env)
    started = time.monotonic()
    with worker_turn_seat(spec.timeout_seconds) if spawns else nullcontext():
        left = spec.timeout_seconds - (time.monotonic() - started)
        text = asyncio.run(_run_turn(resolved, options, prompt, timeout_seconds=left))
    return text.strip() or None


def run_one_shot_strict(
    prompt: str, spec: OneShotSpec, *, harness: Harness | None = None, child_env: ChildEnvResolver | None = None
) -> str | None:
    """Run one clean-room, tier-resolved, harness-routed turn for *prompt*; the text, or ``None`` when empty.

    Resolves the harness (:func:`~teatree.agents.harness.resolve_harness`, or the
    injected *harness* for tests). A harness that spawns the ``claude`` CLI gets the credential env the
    configured provider resolves (:func:`~teatree.agents._runner_env.system_child_env`, or the
    injected *child_env* resolver), the same resolution every other system pass uses.

    The ambient base-URL guard runs first, outside the try: a misconfiguration that silently routed a
    plan-authenticated turn to a third-party endpoint must never degrade quietly.

    RAISES :class:`OneShotError` when the turn ran and failed — a missing ``claude`` binary, a
    timeout, an SDK/provider error, a failure while resolving the credential env, or a result the CLI
    flagged as an error. It carries the error class and one reason code, and is raised outside every
    handler, so it has no cause, no context and no text from the child that could hold a credential.
    RAISES :class:`~teatree.llm.credentials.CredentialError` when a credential is refused: the ambient
    base-URL guard, a provider credential that resolves from neither the environment nor the ``pass``
    store, and the credential the ``pydantic_ai`` lane resolves LAZILY inside ``harness.open()``. A
    misrouted base URL or a missing key is a configuration fault the operator must see.
    """
    reject_ambient_base_url_redirect()
    resolved = harness if harness is not None else resolve_harness()
    try:
        return _run_checked(resolved, spec, prompt, child_env)
    except CredentialError:
        raise
    except OneShotError as exc:
        failure = OneShotError(exc.kind, exc.code)
    except TimeoutError as exc:
        failure = _OneShotTimeoutError(type(exc).__name__, "timeout")
    except Exception as exc:  # noqa: BLE001 — raised again below as its kind, without the text it carries
        kind = type(exc).__name__
        failure = OneShotError(kind, _reason_code(kind, str(exc)))
    raise failure


def run_one_shot(
    prompt: str, spec: OneShotSpec, *, harness: Harness | None = None, child_env: ChildEnvResolver | None = None
) -> str | None:
    """:func:`run_one_shot_strict` for a best-effort caller: a failed turn is logged and answers ``None``.

    The warning names the error class and the short redacted reason, so a fallback taken for a
    failed turn is never silent. A refused credential still RAISES, never degrades.
    """
    try:
        return run_one_shot_strict(prompt, spec, harness=harness, child_env=child_env)
    except OneShotError as exc:
        logger.warning("one-shot turn failed: %s", exc)
        return None


__all__ = ["OneShotError", "OneShotSpec", "run_one_shot", "run_one_shot_strict"]
