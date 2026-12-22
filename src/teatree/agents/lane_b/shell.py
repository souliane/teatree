"""Shell capability — a denylist/timeout-guarded command runner exposed as ``Bash``.

A single tool on a teatree-owned ``FunctionToolset``, exposed to the model under the
skill/SDK name ``Bash`` (:mod:`teatree.agents.lane_b.tool_names`). The coarse
denylist + per-command timeout live here; the AUTHORITATIVE parity surface is the
shared hard-deny gate registry (:mod:`teatree.agents.lane_b.gating`), which wraps
this toolset and is consulted for the exact same set of refusals Lane A's
PreToolUse hook enforces. This module's denylist is only a cheap first cut so an
obviously-destructive command is refused even before the gate wrapper runs.
"""

import asyncio
import itertools
import secrets
import shutil
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from typing import Final

from pydantic_ai.toolsets.function import FunctionToolset

from teatree.agents.lane_b.config import LaneBToolConfig
from teatree.agents.lane_b.confined_files import ConfinedRoots
from teatree.agents.lane_b.tool_errors import ToolInputError
from teatree.agents.lane_b.tool_names import TOOL_BASH
from teatree.utils.process_group import spawn_group_leader, stop_process_group
from teatree.utils.run import redact_secrets

SHELL_OUTPUT_DIR: Final = Path(".t3-cache") / "tool-output"


class ShellDeniedError(ToolInputError, RuntimeError):
    """A command matched the coarse Shell denylist — refused before execution."""


class ShellTimeoutError(ToolInputError, RuntimeError):
    """A command exceeded its per-call wall-clock ceiling — a ``ToolInputError``.

    The model chose (or was handed) a command that ran too long — same family as a
    denied path or a bad substring: it can retry narrower or backgrounded, so this is
    retryable, unlike a bare ``subprocess.TimeoutExpired``.
    """


def _denylisted(command: str, denylist: tuple[str, ...]) -> str | None:
    """Return the matched denylist entry, or ``None`` when the command is clear."""
    normalized = " ".join(command.split())
    return next((entry for entry in denylist if entry in normalized), None)


class _OutputKeeper:
    """Writes a capped run's whole output under the worktree, so the model can ``Read`` what the cap left out."""

    def __init__(self, root: Path, max_bytes: int) -> None:
        self._root = root
        self._max_bytes = max_bytes
        self._runs = itertools.count(1)

    def cap(self, text: str) -> str:
        """Keep the head and the tail — a test run's verdict is at its end, the command's echo at its start."""
        encoded = text.encode()
        if self._max_bytes <= 0 or len(encoded) <= self._max_bytes:
            return text
        half = self._max_bytes // 2
        label = _cap_label(self._max_bytes)
        try:
            kept = self._keep(encoded)
        except OSError as exc:
            marker = (
                f"[... {len(encoded) - 2 * half} of {len(encoded)} bytes not shown (the "
                f"{label} Bash output cap) — the whole output could NOT be saved: "
                f"{exc}; Read the displayed head and tail ...]"
            )
        else:
            marker = (
                f"[... {len(encoded) - 2 * half} of {len(encoded)} bytes not shown (the "
                f"{label} Bash output cap) — the whole output is in {kept}; "
                "Read it with offset/limit ...]"
            )
        return f"{encoded[:half].decode(errors='ignore')}\n{marker}\n{encoded[-half:].decode(errors='ignore')}"

    def _keep(self, encoded: bytes) -> Path:
        confined = ConfinedRoots(self._root)
        directory = self._root.resolve() / SHELL_OUTPUT_DIR
        # Self-ignoring, because not every repo a dispatch works in ignores .t3-cache/.
        confined.write_text(directory / ".gitignore", "*\n")
        name = f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}-{next(self._runs)}-{secrets.token_hex(4)}.log"
        confined.write_bytes(directory / name, encoded, mode=0o600)
        return SHELL_OUTPUT_DIR / name


def _cap_label(max_bytes: int) -> str:
    return f"{max_bytes // 1024} KiB" if max_bytes % 1024 == 0 else f"{max_bytes}-byte"


def _resolve_shell() -> str:
    """Resolve an ABSOLUTE path to a POSIX ``-c`` shell, preferring ``bash``.

    ``["bash", "-c", cmd]`` assumed ``bash`` sits first on ``PATH`` — a bare-name
    assumption inside the OS-agnostic tool constraint that breaks when ``bash`` is
    installed at a non-first location (Homebrew ``/opt/homebrew/bin``) or ``PATH`` is
    unusual. Resolving the absolute path via :func:`shutil.which` documents the
    POSIX-shell requirement portably and keeps the runner working regardless of
    ``PATH`` ordering. Falls back to POSIX ``sh`` (pipes/redirects the tool relies on
    are POSIX-portable), and finally to the bare ``"bash"`` name so the runner still
    surfaces a clear "not found" rather than silently mis-resolving.
    """
    return shutil.which("bash") or shutil.which("sh") or "bash"


def _text(raw: bytes) -> str:
    return raw.decode(errors="replace").replace("\r\n", "\n").replace("\r", "\n")


def build_shell_toolset(config: LaneBToolConfig) -> FunctionToolset[None]:
    """Assemble the Shell ``FunctionToolset`` bound to *config*'s knobs.

    The command runs with ``cwd`` pinned to the worktree root (or the process cwd
    when the task has none), under *config*'s pinned child env, as the leader of its
    own session. With an isolated shell on *config* it runs in that shell's venue and is never started here.
    A timeout, or the model run being cancelled (a live ``pause``, also
    while the command is still being spawned), kills that whole group before it
    propagates, without waiting for pipes a descendant outside the group still holds.
    Two things survive that: a background child left by a command that returns normally
    (a leaderless group that ``t3 tool reap-orphan-groups`` reclaims once it is old and
    burning) and a descendant that left the session (``setsid``). A denylist hit raises
    :class:`ShellDeniedError`; a timeout raises :class:`ShellTimeoutError` — both
    ``ToolInputError`` — so the gate wrapper
    (:class:`~teatree.agents.lane_b.gating.HardDenyToolset`) turns either into a
    retryable ``ModelRetry`` instead of crashing the run. The command is passed
    through a resolved POSIX ``-c`` shell
    (:func:`_resolve_shell`, absolute path preferring ``bash``) so the argv-based
    runner still evaluates a full shell string (pipes, redirects).

    The combined output is bounded by :class:`_OutputKeeper` to
    ``config.shell_max_output_bytes`` before it is returned, with the whole output kept
    in a file the marker names. That bounds what every LATER request of the thread
    re-sends; the command itself always runs to completion and is never failed on its
    output size.
    """
    toolset: FunctionToolset[None] = FunctionToolset()
    cwd = str(config.fs_root) if config.fs_root else str(Path.cwd())
    shell_bin = _resolve_shell()
    keeper = _OutputKeeper(Path(cwd), config.shell_max_output_bytes)

    async def run_here(command: str) -> tuple[int, str]:
        process = await spawn_group_leader(
            asyncio.create_subprocess_exec(
                shell_bin,
                "-c",
                command,
                cwd=cwd,
                env=config.shell_env or None,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
        )
        try:
            async with asyncio.timeout(config.shell_timeout_seconds):
                stdout, stderr = await process.communicate()
        except TimeoutError:
            await stop_process_group(process)
            raise
        except asyncio.CancelledError:
            await stop_process_group(process)
            raise
        return process.returncode or 0, f"{_text(stdout)}{_text(stderr)}"

    async def execute(command: str) -> tuple[int, str]:
        try:
            if config.isolated_shell is not None:
                return await config.isolated_shell.run(
                    command, cwd=Path(cwd), env=config.shell_env, seconds=config.shell_timeout_seconds
                )
            return await run_here(command)
        except TimeoutError as exc:
            # Redacted: this text can end up in a TaskAttempt.error record, not just the model's own turn.
            msg = f"command timed out after {config.shell_timeout_seconds}s: {redact_secrets(command)}"
            raise ShellTimeoutError(msg) from exc

    async def shell(command: str) -> str:
        """Run a shell command in the worktree and return its combined output.

        Past the output cap only the head and tail come back; the marker between them names the file holding all of it.
        """
        denied = _denylisted(command, config.shell_denylist)
        if denied is not None:
            msg = f"command refused: matches Shell denylist entry {denied!r}"
            raise ShellDeniedError(msg)
        started = monotonic() if config.cache_lifetime_seconds is not None else None
        status, combined = await execute(command)
        output = keeper.cap(f"exit={status}\n{combined}")
        if (
            started is not None
            and config.cache_lifetime_seconds is not None
            and monotonic() - started >= config.cache_lifetime_seconds
        ):
            return output + (
                "\n[cache-wait] This foreground command may have expired the prompt cache; "
                "run long waits in background."
            )
        return output

    # Exposed to the model as ``Bash`` (the skill/SDK vocabulary) so a skill saying
    # ``Bash`` names this tool; the pythonic ``shell`` function name stays local.
    toolset.add_function(shell, takes_ctx=False, name=TOOL_BASH)
    return toolset
