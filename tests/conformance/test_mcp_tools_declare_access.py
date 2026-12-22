"""Every MCP tool declares who may call it, in ``mcp/access.py``, and the access rules live there alone."""

import ast
import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.backends.types import Service
from teatree.core.overlay import OverlayConfig
from teatree.core.overlays.connectors import ConnectorHooks
from teatree.mcp import access
from teatree.mcp.server import UnclassifiedToolError, build_server
from tests.conformance._src_tree import SRC_DIR, src_modules

ACCESS_MODULE = "mcp/access.py"
ACCESS_DEFINITIONS = frozenset({"role_of", "owns", "caller_refusal", "TOOL_ACCESS", "_SUBJECT_TICKETS", "listed_to"})
_MAILBOX_ENV = {"T3_AGENT_MAILBOX_SOCKET": "/tmp/missing.sock", "T3_AGENT_MAILBOX_TOKEN": "test-token"}


class _EveryService(ConnectorHooks):
    config = OverlayConfig(required_third_party_services=frozenset(Service))


def _full_surface() -> set[str]:
    with (
        patch.dict("os.environ", _MAILBOX_ENV),
        patch("teatree.mcp.server.get_all_overlays", return_value={"a": _EveryService()}),
    ):
        return {
            tool.name
            for server in (build_server(), build_server(over_network=True))
            for tool in asyncio.run(server.list_tools())
        }


@contextmanager
def _unclassified(tool: str) -> Iterator[None]:
    with patch.dict(access.TOOL_ACCESS):
        del access.TOOL_ACCESS[tool]
        yield


class TestEveryToolIsClassified(TestCase):
    def test_the_full_surface_is_exactly_the_access_table(self) -> None:
        assert _full_surface() == set(access.TOOL_ACCESS)

    def test_a_tool_without_a_class_fails_the_build(self) -> None:
        with _unclassified("ticket_get"), pytest.raises(UnclassifiedToolError, match="ticket_get"):
            _full_surface()

    def test_a_read_only_build_also_refuses_an_unclassified_tool(self) -> None:
        with (
            _unclassified("pr_create"),
            patch("teatree.mcp.server.get_all_overlays", return_value={}),
            pytest.raises(UnclassifiedToolError, match="pr_create"),
        ):
            build_server(read_only=True)


def _access_definitions(tree: ast.Module) -> list[str]:
    found = [
        node.name
        for node in tree.body
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name in ACCESS_DEFINITIONS
    ]
    found += [
        target.id
        for node in tree.body
        if isinstance(node, ast.Assign | ast.AnnAssign)
        for target in (node.targets if isinstance(node, ast.Assign) else [node.target])
        if isinstance(target, ast.Name) and target.id in ACCESS_DEFINITIONS
    ]
    found += [
        node.value for node in ast.walk(tree) if isinstance(node, ast.Constant) and node.value == "mcp_caller_role"
    ]
    found += [
        node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute) and node.attr == "mcp_caller_role"
    ]
    return found


def test_only_the_access_module_defines_an_access_rule_or_reads_the_role_hook() -> None:
    found = {
        str(path.relative_to(SRC_DIR)): names
        for path, tree in src_modules()
        if (names := _access_definitions(tree)) and str(path.relative_to(SRC_DIR)) != ACCESS_MODULE
    }

    assert found == {}


def test_the_access_module_holds_every_rule() -> None:
    tree = ast.parse((SRC_DIR / ACCESS_MODULE).read_text(encoding="utf-8"))

    assert set(_access_definitions(tree)) == ACCESS_DEFINITIONS | {"mcp_caller_role"}


def test_the_scan_sees_a_second_rule_in_any_spelling(tmp_path: Path) -> None:
    planted = tmp_path / "planted.py"
    planted.write_text(
        "def owns(caller, subject):\n    return True\n"
        "def f(overlay):\n    return getattr(overlay, 'mcp_caller_role', None)\n"
        "def g(overlay):\n    return overlay.mcp_caller_role\n",
        encoding="utf-8",
    )

    assert sorted(_access_definitions(ast.parse(planted.read_text(encoding="utf-8")))) == [
        "mcp_caller_role",
        "mcp_caller_role",
        "owns",
    ]
