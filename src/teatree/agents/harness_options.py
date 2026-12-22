"""The neutral, provider-agnostic option contract past the harness boundary.

:meth:`Harness.open` still accepts the vendor ``claude_agent_sdk.ClaudeAgentOptions`` at the
seam boundary: the ``claude_sdk`` backend hands it straight to ``ClaudeSDKClient``, and
re-homing the SDK-specific surface (``mcp_servers``, hooks, tool permissions) onto a
fully-neutral ``open`` signature is the strangler-fig migration the redesign doc's
port-surface table defers to a later PR. That deferral is why the boundary type is still the
vendor one — documented on the ``Harness`` protocol.

But a PROVIDER-AGNOSTIC backend (``pydantic_ai`` today) must not thread the vendor type through its own logic.
:class:`HarnessOptions` is that
neutral value: :class:`~teatree.agents.harness.PydanticAiHarness` adapts the vendor options
into it ONCE at the top of ``open`` (:meth:`HarnessOptions.from_sdk_options`) and reads only
neutral fields afterward — model resolution, reasoning effort, the tool jail root/env — so the
vendor type never leaks past the boundary into provider-agnostic code. The factory overlay builds
its provider-agnostic dispatch against this type, not against ``ClaudeAgentOptions``.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from claude_agent_sdk import ClaudeAgentOptions

from teatree.agents.live_delivery import MAILBOX_AUTH_ENV, MAILBOX_PHASE_ENV, MAILBOX_SOCKET_ENV
from teatree.agents.live_mailbox_client import MailboxClient
from teatree.core.mcp_registration import TEATREE_MCP_SERVER_NAME, serve_flags_of

if TYPE_CHECKING:
    from teatree.agents.claude_coordinator_limits import CoordinatorLimits


def extract_system_prompt(options: ClaudeAgentOptions) -> str:
    """Pull the portable custom system context out of the vendor *options* (the SDK adapter).

    ``ClaudeAgentOptions.system_prompt`` is normally a ``SystemPromptPreset``
    (``{"type": "preset", "preset": "claude_code", "append": <context>}``) — the
    ``claude_code`` preset itself is meaningless outside the bundled CLI, so only the appended
    custom context is portable; a plain ``str`` (as tests build) is used as-is; anything else
    (a ``SystemPromptFile`` reference, or ``None``) has no portable content here. This is the
    one field :class:`HarnessOptions` TRANSFORMS rather than copies verbatim.
    """
    prompt = options.system_prompt
    if isinstance(prompt, str):
        return prompt
    if isinstance(prompt, dict) and prompt.get("type") == "preset":
        return str(prompt.get("append", ""))
    return ""


@dataclass(frozen=True, slots=True)
class HarnessOptions:
    """The provider-agnostic subset of agent options a non-Claude backend consumes.

    *   ``model`` — the resolved model id (``None`` → the backend's own default).
    *   ``effort`` — the reasoning-effort rung, unvalidated here (the backend maps it to its
        own vocabulary; e.g. :func:`~teatree.agents.harness.resolve_effort`).
    *   ``system_prompt`` — the PLAIN custom system context (the SDK ``claude_code`` preset is
        already stripped in the adapter, so a backend uses this string as-is).
    *   ``cwd`` — the resolved task worktree (the Lane-B File System jail root).
    *   ``add_dirs`` — the extra directories the spawn may read beyond ``cwd``.
    *   ``env`` — the pinned child-env overrides (merged over the ambient env by the tool layer).
    * ``max_turns`` — the caller's hard turn cap; a POSITIVE value wins over the lane's own
        ``request_limit`` in :meth:`~teatree.agents.harness.PydanticAiHarness.open`. ``0``
        (agent dispatch's value, and the SDK-``None`` coercion) leaves the run uncapped.
    """

    model: str | None = None
    effort: str | None = None
    system_prompt: str = ""
    cwd: str | None = None
    add_dirs: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict, repr=False)
    max_turns: int = 0
    mailbox: MailboxClient | None = None
    mcp_serve_flags: tuple[str, ...] | None = None
    coordinator_screen: "CoordinatorLimits | None" = field(default=None, repr=False)

    @classmethod
    def from_sdk_options(cls, options: ClaudeAgentOptions) -> "HarnessOptions":
        """Adapt the vendor ``ClaudeAgentOptions`` into the neutral options at the ``open`` boundary."""
        servers = options.mcp_servers if isinstance(options.mcp_servers, dict) else {}
        teatree = servers.get(TEATREE_MCP_SERVER_NAME)
        identity = teatree.get("env") if isinstance(teatree, dict) else None
        return cls(
            model=options.model,
            effort=options.effort,
            system_prompt=extract_system_prompt(options),
            # ``ClaudeAgentOptions.cwd`` is ``str | Path | None``; the neutral type carries a
            # plain path string (a Path is more vendor/OS-coupled than its string form).
            cwd=str(options.cwd) if options.cwd else None,
            add_dirs=tuple(str(directory) for directory in options.add_dirs),
            env={
                key: value
                for key, value in (options.env or {}).items()
                if key not in {MAILBOX_SOCKET_ENV, MAILBOX_AUTH_ENV, MAILBOX_PHASE_ENV}
            },
            # ``ClaudeAgentOptions.max_turns`` is ``int | None``; coerce SDK-``None`` (and 0) to
            # 0 so only a genuinely positive cap wins over the lane's ``request_limit``.
            max_turns=options.max_turns or 0,
            mailbox=MailboxClient.from_env(identity if isinstance(identity, Mapping) else options.env or {}),
            mcp_serve_flags=serve_flags_of(teatree),
            coordinator_screen=_coordinator_screen_of(options.hooks),
        )


def _coordinator_screen_of(hooks: object) -> "CoordinatorLimits | None":
    from teatree.agents.claude_coordinator_limits import limits_of

    return limits_of(hooks)
