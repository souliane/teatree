"""Verify teatree's own plugin-bundled MCP server entry.

The plugin's ``.mcp.json`` at the repo root (the convention official Claude
Code plugins use: a flat or ``mcpServers``-wrapped map of server name to
config, beside ``.claude-plugin/``) declares one remote ``http`` server whose
URL is the plugin option ``mcp_url``. The plugin launches no process: the server
it reaches is ``t3 mcp serve --http`` on the factory (:mod:`teatree.mcp.server`).
The factory's own dispatches still launch ``t3 mcp serve`` over stdio with the
constants below.

What *is* required is catching drift: a hand-edited or accidentally-deleted
``.mcp.json`` would silently leave agents shelling out to the CLI again
instead of calling the structured-search tools, with no loud signal. This
module is the single chokepoint both ``t3 setup``
(:mod:`teatree.cli.setup.mcp_registrar`) and ``t3 doctor check``
(``_check_teatree_mcp_registration`` in :mod:`teatree.cli.doctor.checks_mcp`)
read, so the two surfaces can never drift on what "correctly registered"
means.
"""

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path

from teatree.core.modelkit.phase_tools import MCP_WRITE, OWN_MESSAGE_WRITES, mcp_write_tools_for_phase, tools_for_phase
from teatree.core.modelkit.phases import COORDINATING_PHASE, normalize_phase

MCP_JSON_FILENAME = ".mcp.json"
TEATREE_MCP_SERVER_NAME = "teatree"
EXPECTED_COMMAND = "t3"
EXPECTED_ARGS = ("mcp", "serve")
INTERACTIVE_ARG = "--interactive"
REMOTE_TRANSPORT = "http"
#: The plugin option (``userConfig.mcp_url`` in ``.claude-plugin/plugin.json``) that names the server.
REMOTE_URL_TEMPLATE = "${user_config.mcp_url}"
#: Appended for a dispatch whose phase may not write through the server.
READ_ONLY_ARG = "--read-only"
#: Names one write tool a read-only server still registers.
ALLOW_WRITE_ARG = "--allow-write"
#: Names one write tool a server withholds although its other flags grant it (repeatable).
WITHHOLD_WRITE_ARG = "--withhold-write"
#: Serves the server as a colleague instead of an admin.
COLLEAGUE_ARG = "--colleague"
#: Asks for a stdio server's calls to be the owner's; a person's own launcher adds it and no dispatch does.
AS_OWNER_ARG = "--as-owner"


@dataclass(frozen=True, slots=True)
class StdioLaunch:
    """Whom a stdio launch asks to be served as."""

    colleague: bool = False
    as_owner: bool = False


@dataclass(frozen=True, slots=True)
class McpRegistrationOutcome:
    """The result of verifying teatree's own MCP server registration."""

    ok: bool
    message: str


def read_only_serve_flags(allowed_writes: Iterable[str]) -> list[str]:
    """The ``mcp serve`` flags of a read-only launch that still registers *allowed_writes*."""
    return [READ_ONLY_ARG, *(arg for tool in sorted(allowed_writes) for arg in (ALLOW_WRITE_ARG, tool))]


def allowed_writes_of(serve_flags: Sequence[str]) -> frozenset[str] | None:
    """The write tools a server launched with *serve_flags* registers; ``None`` when it registers every one."""
    if READ_ONLY_ARG not in serve_flags:
        return None
    return frozenset(tool for flag, tool in pairwise(serve_flags) if flag == ALLOW_WRITE_ARG)


@dataclass(frozen=True, slots=True)
class ServedWrites:
    """The write tools a server launched with given flags serves: every one or those named, less the withheld."""

    allowed: frozenset[str] | None
    withheld: frozenset[str]

    @classmethod
    def of(cls, serve_flags: Sequence[str]) -> "ServedWrites":
        withheld = frozenset(tool for flag, tool in pairwise(serve_flags) if flag == WITHHOLD_WRITE_ARG)
        return cls(allowed_writes_of(serve_flags), withheld)

    def grants(self, tool: str) -> bool:
        return tool not in self.withheld and (self.allowed is None or tool in self.allowed)


def serve_flags_for_phase(phase: str) -> list[str]:
    """The phase surface, with requester-owned message changes reserved for coordinating."""
    if normalize_phase(phase) == COORDINATING_PHASE:
        return read_only_serve_flags(mcp_write_tools_for_phase(phase) | OWN_MESSAGE_WRITES)
    if MCP_WRITE in tools_for_phase(phase):
        return [arg for tool in sorted(OWN_MESSAGE_WRITES) for arg in (WITHHOLD_WRITE_ARG, tool)]
    return read_only_serve_flags(mcp_write_tools_for_phase(phase))


def serve_flags_of(server: object) -> tuple[str, ...] | None:
    """The flags a dispatch launched teatree's server with, or ``None`` when no such server was launched."""
    args = server.get("args") if isinstance(server, dict) else None
    if not isinstance(args, list) or tuple(args[: len(EXPECTED_ARGS)]) != EXPECTED_ARGS:
        return None
    return tuple(str(arg) for arg in args[len(EXPECTED_ARGS) :])


def run_serve_flags(launched: Sequence[str] | None, phase: str) -> list[str]:
    """The flags a run's teatree server was launched with, else the ones its phase launches."""
    if launched is not None:
        return list(launched)
    return serve_flags_for_phase(phase) if phase else []


def grants_write(serve_flags: Sequence[str], tool: str) -> bool:
    return ServedWrites.of(serve_flags).grants(tool)


def mcp_json_path(repo: Path) -> Path:
    """The path a teatree clone's plugin-bundled ``.mcp.json`` lives at."""
    return repo / MCP_JSON_FILENAME


def read_declared_mcp_servers(path: Path) -> dict[str, dict]:
    """The ``{server_name: launch_config}`` map declared at *path*.

    Accepts both shapes Claude Code's plugin ``.mcp.json`` loader tolerates —
    a flat map (``{"teatree": {...}}``, the shape most official marketplace
    plugins ship) and one wrapped in a top-level ``mcpServers`` key (the shape
    the plugin-reference docs show, and the shape teatree itself ships). A
    missing, unreadable, or malformed file reads as "no servers declared"
    (``{}``) rather than raising — the caller decides what an empty result
    means for its own OK/WARN/FAIL posture.
    """
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    wrapped = data.get("mcpServers")
    servers = wrapped if isinstance(wrapped, dict) else data
    return {name: cfg for name, cfg in servers.items() if isinstance(cfg, dict)}


def remote_entry_fault(entry: Mapping[str, object]) -> str:
    """What keeps *entry* from being the plugin's one remote server; empty when it is."""
    if entry.keys() & {"command", "args", "env"}:
        return "launches a command, and the plugin starts no process on a laptop"
    if entry.get("type") != REMOTE_TRANSPORT:
        return f"has type {entry.get('type')!r}, expected {REMOTE_TRANSPORT!r}"
    if entry.get("url") != REMOTE_URL_TEMPLATE:
        return f"has url {entry.get('url')!r}, expected the plugin option {REMOTE_URL_TEMPLATE}"
    if not entry.get("headersHelper"):
        return "has no headersHelper, so no request would carry a sign-in"
    return ""


def verify_teatree_mcp_registration(repo: Path) -> McpRegistrationOutcome:
    """Verify *repo* ships the remote ``teatree`` entry in ``.mcp.json``.

    Structural only — no live probe. ``t3 doctor check`` pairs it with the
    exercising liveness check (:mod:`teatree.mcp.liveness`); ``t3 setup`` uses
    this alone, since it only needs to confirm the file it ships is intact.
    """
    path = mcp_json_path(repo)
    entry = read_declared_mcp_servers(path).get(TEATREE_MCP_SERVER_NAME)
    if entry is None:
        return McpRegistrationOutcome(
            ok=False,
            message=(
                f"{path} does not declare the '{TEATREE_MCP_SERVER_NAME}' MCP server. "
                "Agents fall back to shelling out to the t3 CLI for structured reads instead "
                "of calling the read-only search tools."
            ),
        )
    if fault := remote_entry_fault(entry):
        return McpRegistrationOutcome(ok=False, message=f"{path} declares '{TEATREE_MCP_SERVER_NAME}' and it {fault}.")
    return McpRegistrationOutcome(
        ok=True,
        message=(
            f"MCP server '{TEATREE_MCP_SERVER_NAME}' registered via {path} "
            "(plugin-bundled remote server; Claude Code connects once the t3 plugin is enabled)."
        ),
    )


__all__ = [
    "ALLOW_WRITE_ARG",
    "AS_OWNER_ARG",
    "COLLEAGUE_ARG",
    "EXPECTED_ARGS",
    "EXPECTED_COMMAND",
    "MCP_JSON_FILENAME",
    "READ_ONLY_ARG",
    "REMOTE_TRANSPORT",
    "REMOTE_URL_TEMPLATE",
    "TEATREE_MCP_SERVER_NAME",
    "WITHHOLD_WRITE_ARG",
    "McpRegistrationOutcome",
    "ServedWrites",
    "StdioLaunch",
    "grants_write",
    "mcp_json_path",
    "read_declared_mcp_servers",
    "read_only_serve_flags",
    "remote_entry_fault",
    "run_serve_flags",
    "serve_flags_for_phase",
    "serve_flags_of",
    "verify_teatree_mcp_registration",
]
