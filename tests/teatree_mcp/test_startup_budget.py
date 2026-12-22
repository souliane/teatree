"""Startup guards for the ``t3 mcp serve`` stdio server.

The MCP client spawns this server ONCE at session start, times out the
``initialize`` handshake, and never retries — so both a crashing import and a
merely slow one surface as the same opaque "connection closed"/"request timed
out". Each fault below therefore gets a test rather than a doctor WARN, because
a WARN sitting among twenty benign host/container-boundary WARNs is not a signal.

Startup cost is asserted as an IMPORT-GRAPH property, not a wall clock: this
server also runs inside a saturated worker container where elapsed time swings
by tens of seconds between identical runs, so a timing budget would be flaky
while the set of imported modules stays exact.
"""

import importlib.metadata
import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import NamedTuple
from unittest.mock import patch

import pytest

from tests._budget_report import import_report

_REPO_ROOT = Path(__file__).resolve().parents[2]

# Agent SDKs and rich Markdown parsing must stay out of MCP startup.
# `openai` arrives via `pydantic_ai.models.openai` and cost ~18s of every `t3`
# invocation when `AgentsConfig.ready()` imported the harness eagerly.
FORBIDDEN_STARTUP_MODULES = ("openai", "pydantic_ai", "litellm", "anthropic", "claude_agent_sdk", "markdown_it", "jwt")

# Ceiling on the whole import graph, so a NEW heavy dependency cannot slip in
# under a different name than those above. The headroom absorbs ordinary growth.
MAX_STARTUP_MODULES = 2380
MIN_STARTUP_HEADROOM_MODULES = 25

_PROBE = """
import json, sys

from teatree.utils.django_bootstrap import ensure_django

ensure_django()
import teatree.cli  # noqa: F401 — the CLI surface `t3 mcp serve` loads before dispatching
from teatree.mcp.server import build_server

build_server()
forbidden = {forbidden!r}
print(json.dumps({{
    "loaded": sorted(m for m in forbidden if m in sys.modules),
    "count": len(sys.modules),
    "modules": sorted(sys.modules),
}}))
"""


class StartupImportGraph(NamedTuple):
    """What a clean interpreter loaded to build the MCP server."""

    forbidden_loaded: tuple[str, ...]
    module_count: int
    modules: tuple[str, ...]


def _startup_import_graph() -> StartupImportGraph:
    """Build the MCP server in a CLEAN interpreter and report what it imported.

    A subprocess is load-bearing: the pytest process has already imported the
    agent harness via other tests, so an in-process ``sys.modules`` check would
    pass no matter what this entry point does.
    """
    with TemporaryDirectory(prefix="mcp-startup-") as scratch:
        completed = subprocess.run(
            [sys.executable, "-c", _PROBE.format(forbidden=FORBIDDEN_STARTUP_MODULES)],
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
            env={**os.environ, "XDG_DATA_HOME": scratch},
        )
    if completed.returncode != 0:
        pytest.fail(f"MCP server failed to build:\n{completed.stderr[-4000:]}")
    payload = json.loads(completed.stdout.strip().splitlines()[-1])
    return StartupImportGraph(
        forbidden_loaded=tuple(payload["loaded"]),
        module_count=int(payload["count"]),
        modules=tuple(payload["modules"]),
    )


class TestMcpServeStartupBudget:
    """Asserts import COMPOSITION, so the suite's wall-clock timeout is lifted here.

    Building the server in a cold interpreter is inherently slow on a loaded box;
    the default per-test timeout would kill the probe before it could assert, turning
    a precise "these SDKs loaded" failure into an uninformative timeout.
    """

    @pytest.mark.timeout(300)
    def test_serving_mcp_does_not_import_the_agent_sdks(self) -> None:
        graph = _startup_import_graph()

        assert graph.forbidden_loaded == (), (
            f"`t3 mcp serve` imported {list(graph.forbidden_loaded)} — these SDKs cost "
            "seconds of startup and the MCP tool surface never calls them. Register "
            "runners lazily (see teatree.agents.apps) instead of importing at django.setup()."
        )

    @pytest.mark.timeout(300)
    def test_startup_import_graph_stays_under_the_ceiling(self) -> None:
        graph = _startup_import_graph()

        assert graph.module_count <= MAX_STARTUP_MODULES - MIN_STARTUP_HEADROOM_MODULES, (
            f"`t3 mcp serve` imported {graph.module_count} modules, over the "
            f"{MAX_STARTUP_MODULES - MIN_STARTUP_HEADROOM_MODULES} headroom ceiling — "
            "a new heavy dependency reached CLI startup. Defer it to its first call site. "
            + import_report(graph.modules, _REPO_ROOT, graph.forbidden_loaded)
        )


class TestTheCeilingFailureNamesTheBranch:
    @pytest.mark.timeout(300)
    def test_an_overrun_names_the_import_groups_the_forbidden_package_and_the_branchs_modules(self) -> None:
        with (
            patch.object(sys.modules[__name__], "MAX_STARTUP_MODULES", MIN_STARTUP_HEADROOM_MODULES + 1),
            pytest.raises(
                AssertionError, match=r"largest import groups: .*Forbidden packages loaded: .*Modules this branch"
            ),
        ):
            TestMcpServeStartupBudget().test_startup_import_graph_stays_under_the_ceiling()


class TestMcpSdkEnvironmentParity:
    """The stale-environment fault: a declared-but-not-installed SDK major version.

    ``teatree.mcp.server`` imports ``mcp.server.mcpserver.MCPServer`` (SDK 2.x). A
    tool environment left on 1.x raises ``ModuleNotFoundError`` at import, so the
    server exits before writing a single byte and the client reports only a closed
    connection. The declaration was always correct; nothing verified the env matched it.
    """

    def test_installed_mcp_sdk_provides_the_imported_symbol(self) -> None:
        try:
            from mcp.server.mcpserver import MCPServer
        except ModuleNotFoundError as exc:  # pragma: no cover — only on a stale env
            installed = importlib.metadata.version("mcp")
            pytest.fail(
                f"installed mcp SDK {installed} lacks mcp.server.mcpserver ({exc}). "
                "Rebuild the environment: "
                "`uv tool install --editable . --overrides uv-overrides.txt --reinstall`, "
                "then `/reload-plugins` — Claude Code spawns the server once per session "
                "and will not reconnect a repaired binary on its own."
            )

        assert MCPServer is not None

    def test_installed_mcp_sdk_is_major_version_two(self) -> None:
        installed = importlib.metadata.version("mcp")
        major = int(installed.split(".", maxsplit=1)[0])

        assert major == 2, (
            f"installed mcp SDK is {installed}; teatree.mcp.server targets the 2.x API. "
            "Reinstall the tool environment — see this class's docstring."
        )
