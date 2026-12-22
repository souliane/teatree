"""A run pod's glab and gh refuse and name, from the one route registry, the MCP tool or t3 command per need."""

import asyncio
import re
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from teatree.agent_sandbox.home import RAW_FORGE_GIT_HINT
from teatree.backends.types import Service
from teatree.deploy_layout import FORGE_ROUTES, LAUNCHER_DIRECTORY
from teatree.mcp.server import build_server
from tests._overlay_hooks import ServiceOverlay

REPO = Path(__file__).resolve().parents[2]
ROUTES = REPO / FORGE_ROUTES
CLIS = ("glab", "gh")


def _rows() -> list[tuple[str, str, str]]:
    rows = [line.split("\t") for line in ROUTES.read_text(encoding="utf-8").splitlines() if line and line[0] != "#"]
    return [(cli, operation, replacement) for cli, operation, replacement in rows]


def _routes(cli: str) -> list[tuple[str, str]]:
    return [(operation, replacement) for row_cli, operation, replacement in _rows() if row_cli == cli]


def test_every_route_belongs_to_a_launcher_and_each_launcher_has_routes() -> None:
    assert {cli for cli, _, _ in _rows()} == set(CLIS)


@pytest.mark.parametrize("cli", CLIS)
def test_the_stub_refuses_and_prints_every_route_of_its_cli(cli: str) -> None:
    ran = subprocess.run(
        [str(REPO / LAUNCHER_DIRECTORY / cli), "pr", "view", "3"], capture_output=True, text=True, check=False
    )

    assert ran.returncode == 1
    assert ran.stderr.splitlines()[0].startswith(f"{cli} has no forge login")
    shown = [" ".join(line.split()) for line in ran.stderr.splitlines()[1:]]
    assert shown == [f"{operation} {replacement}" for operation, replacement in _routes(cli)]


@pytest.mark.parametrize("cli", CLIS)
def test_the_stub_spells_no_route_of_its_own(cli: str) -> None:
    assert "mcp__" not in (REPO / LAUNCHER_DIRECTORY / cli).read_text(encoding="utf-8")


class TestDeployForgeRoutes:
    @pytest.mark.django_db
    def test_every_mcp_tool_the_registry_names_is_one_the_server_serves(self) -> None:
        overlay = ServiceOverlay(Service.GITHUB, Service.GITLAB)
        with patch("teatree.mcp.server.get_all_overlays", return_value={"a": overlay}):
            served = {tool.name for tool in asyncio.run(build_server().list_tools())}
        named = {name for _, _, replacement in _rows() for name in re.findall(r"mcp__teatree__(\w+)", replacement)}

        assert named
        assert named <= served


def test_the_slot_git_hint_names_the_registrys_push_and_fetch_commands() -> None:
    [replacement] = [replacement for operation, replacement in _routes("glab") if operation == "push, fetch"]
    commands = [command.strip().removesuffix("...").strip() for command in replacement.split(";")]

    assert all(command in RAW_FORGE_GIT_HINT for command in commands), (commands, RAW_FORGE_GIT_HINT)
