"""Thin config shim mapping teatree's gate config onto the Lane-B tool knobs.

Lane B (``pydantic_ai``) adopts teatree-owned Shell and File System
capabilities. This module is the ONLY place that maps a dispatch's context (the
worktree cwd, the phase, the gate settings) onto the concrete knobs those
capabilities read — no capability module reaches into Django settings itself, so
the whole tool layer is driven by one injectable dataclass a test can build by
hand with no DB.
"""

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Final

from teatree.agents.harness_options import HarnessOptions
from teatree.agents.lane_b.gating import DEFAULT_MAX_DENIALS
from teatree.agents.lane_b.isolated_shell import IsolatedShell
from teatree.agents.live_delivery import MAILBOX_AUTH_ENV, MAILBOX_SOCKET_ENV
from teatree.agents.live_mailbox_client import MailboxClient
from teatree.utils.env import environ

if TYPE_CHECKING:
    from teatree.agents.claude_coordinator_limits import CoordinatorLimits

#: Shell command prefixes refused outright on Lane B regardless of phase — the
#: irreversible/destructive set. This is a coarse denylist ON TOP OF the shared
#: hard-deny gate registry (:mod:`teatree.agents.lane_b.gating`); the registry is
#: the authoritative parity surface, this is a cheap first cut.
_DEFAULT_SHELL_DENYLIST: tuple[str, ...] = (
    "rm -rf /",
    "shutdown",
    "reboot",
    "mkfs",
    ":(){",  # fork bomb
)

#: A generous per-command wall-clock ceiling. A genuinely long build/test step is
#: bounded by the run-level watchdog, not this; the per-command timeout only trips
#: a single hung invocation.
_DEFAULT_SHELL_TIMEOUT_SECONDS: float = 600.0

#: The per-call output ceiling: it shrinks what a turn CARRIES and never fails the command; ``0`` is uncapped.
AGENT_SHELL_MAX_OUTPUT_BYTES: Final[int] = 16384


#: Phases whose own contract is "walk the tree / execute-and-verify via shell" —
#: several corrective shell retries (a scoped re-probe after a too-broad ``find``,
#: a :class:`~teatree.agents.lane_b.gating.HardDenyToolset` refusal on a path
#: outside the jail) are the expected path for this shape of work, not a sign of
#: trouble. Left at the tight defaults, pydantic-ai's own per-tool retry ceiling
#: (1) and ``HardDenyToolset``'s cumulative denial cap
#: (:data:`~teatree.agents.lane_b.gating.DEFAULT_MAX_DENIALS`, 3) both abort the
#: WHOLE dispatch on the very next corrective attempt.
_SHELL_EXPLORATION_PHASES: Final[frozenset[str]] = frozenset(
    {"architectural_review", "bughunt", "dogfood_smoke", "backlog_sweep"}
)
_SHELL_EXPLORATION_TOOL_RETRIES: Final[int] = 10
_SHELL_EXPLORATION_MAX_DENIALS: Final[int] = 15


@dataclass(frozen=True)
class LaneBToolConfig:
    """Everything the Lane-B tool layer needs, resolved once per dispatch.

    ``fs_root`` is the worktree the File System capability is jailed to; every
    read/write/edit/search path is resolved WITHIN it (path-traversal
    prevention). ``None`` when the task has no on-disk worktree, which disables
    the write/edit/search tools and narrows ``Read`` to the registered skill files
    (:mod:`teatree.agents.skill_files`). ``phase`` is the canonical phase token; it drives the phase-scoped
    toolset filter (:mod:`teatree.core.modelkit.phase_tools`). ``read_roots`` are the
    spawn's extra ``add_dirs``, reachable by the read tool alone. Empty string = no
    phase-scoping (every assembled tool is exposed), the construction-time
    default so an un-phased ``PydanticAiHarness()`` stays text-only.
    ``shell_denylist`` / ``shell_timeout_seconds`` / ``shell_max_output_bytes``
    are the coarse Shell knobs; ``0`` bytes means uncapped output.
    ``isolated_shell``, when set, runs every shell command in an agent slot instead of this process; ``task_id``
    names the task whose grant the run's teatree MCP tools act under.
    ``shell_env`` is the RESOLVED child environment (base ``os.environ`` MERGED
    with any pinned overrides), never a bare override set — a subprocess ``env=``
    REPLACES the environment, so passing only the credential overrides would strip
    ``PATH``/``HOME`` from every shell (and then even ``bash`` would not resolve).
    An empty ``shell_env`` means "no overrides pinned → inherit the ambient env".
    """

    fs_root: Path | None = None
    read_roots: tuple[Path, ...] = ()
    phase: str = ""
    shell_denylist: tuple[str, ...] = _DEFAULT_SHELL_DENYLIST
    shell_timeout_seconds: float = _DEFAULT_SHELL_TIMEOUT_SECONDS
    shell_env: dict[str, str] = field(default_factory=dict)
    shell_max_output_bytes: int = AGENT_SHELL_MAX_OUTPUT_BYTES
    cache_lifetime_seconds: float | None = None
    mailbox: MailboxClient | None = None
    serve_flags: tuple[str, ...] | None = None
    coordinator_screen: "CoordinatorLimits | None" = None
    isolated_shell: IsolatedShell | None = None
    task_id: int | None = None

    @property
    def shell_tool_retries(self) -> int | None:
        """Per-tool retry override for :attr:`phase`, ``None`` to inherit pydantic-ai's own default.

        Derived from ``phase`` (not a stored field) so direct construction and
        :meth:`from_options` can never disagree about a given phase's budget.
        """
        return _SHELL_EXPLORATION_TOOL_RETRIES if self.phase in _SHELL_EXPLORATION_PHASES else None

    @property
    def max_denials(self) -> int:
        """:class:`~teatree.agents.lane_b.gating.HardDenyToolset`'s cumulative denial cap for :attr:`phase`."""
        return _SHELL_EXPLORATION_MAX_DENIALS if self.phase in _SHELL_EXPLORATION_PHASES else DEFAULT_MAX_DENIALS

    @classmethod
    def from_options(cls, options: HarnessOptions, *, phase: str = "") -> "LaneBToolConfig":
        """Build the tool config from the neutral harness *options* + *phase*.

        Takes the provider-agnostic :class:`~teatree.agents.harness_options.HarnessOptions`, not
        the vendor ``ClaudeAgentOptions`` — the tool layer's knobs (cwd, env) are
        provider-agnostic, so the vendor type is confined to the harness ``open`` boundary.

        ``options.cwd`` is the worktree :func:`teatree.agents._runner_options._resolve_task_cwd`
        resolved for the task, so it is the natural File System jail root; a
        falsy cwd (no on-disk worktree) leaves ``fs_root`` ``None``.

        ``options.env`` (the pinned child env, if any) is MERGED OVER a snapshot of
        ``os.environ``, and every inherited secret-named variable and mailbox identity is left out
        (:func:`~teatree.agents.coordinator_capabilities.scrubbed_env`, the rule the CLI lane's
        coordinating child is built under): this shell runs in the worker, whose environment holds
        the factory's own credentials. A subprocess ``env=`` REPLACES the whole environment, so the
        merge keeps ``PATH``/``HOME`` present in every command.
        """
        from teatree.agents.coordinator_capabilities import scrubbed_env

        cwd = options.cwd
        fs_root = Path(cwd) if cwd else None
        overrides = dict(options.env or {})
        withheld = {MAILBOX_SOCKET_ENV, MAILBOX_AUTH_ENV, *scrubbed_env(os.environ, overrides)}
        shell_env = {name: value for name, value in {**environ(), **overrides}.items() if name not in withheld}
        read_roots = tuple(Path(directory) for directory in options.add_dirs if directory != cwd)
        return cls(
            fs_root=fs_root,
            read_roots=read_roots,
            phase=phase,
            mailbox=options.mailbox,
            serve_flags=options.mcp_serve_flags,
            coordinator_screen=options.coordinator_screen,
            shell_env=shell_env,
            shell_max_output_bytes=AGENT_SHELL_MAX_OUTPUT_BYTES,
        )
