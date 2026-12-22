"""One builder assembles the MCP tool surface; the access table alone decides what a colleague is offered over HTTPS."""

import ast
import asyncio
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from teatree.backends.types import Service
from teatree.core.overlay import OverlayConfig
from teatree.mcp import access
from teatree.mcp.access import Caller, CallerKind, ToolClass
from teatree.mcp.server import _Surface, build_server
from teatree.types import AskerLevel
from tests._overlay_hooks import StubOverlay
from tests.conformance._src_tree import SRC_DIR, src_modules

SERVER_MODULE = "mcp/server.py"
ACCESS_MODULE = "mcp/access.py"
TOOL_DECLARATION_MODULE = "core/mcp_tool_group.py"
SERVER_CLASSES = frozenset({"MCPServer", "TeatreeMcpServer"})
NETWORK_SWITCH_HOMES = {
    "colleague_over_network": frozenset({ACCESS_MODULE}),
    "over_network": frozenset({ACCESS_MODULE, SERVER_MODULE, "mcp/sign_in.py", "cli/mcp.py"}),
}
_OPTED_IN_CLASSES = frozenset({ToolClass.OWN_SCOPE, ToolClass.OWN_MESSAGE})
_COLLEAGUE_OVER_HTTPS = Caller("gitlab:bo", AskerLevel.COLLEAGUE, CallerKind.PERSON, "iap", over_network=True)


class _EveryService(StubOverlay):
    config = OverlayConfig(required_third_party_services=frozenset(Service))


def _offered_to_a_colleague_over_https() -> set[str]:
    with patch("teatree.mcp.server.get_all_overlays", return_value={"a": _EveryService()}):
        server = build_server(over_network=True)
        return {tool.name for tool in asyncio.run(server.tools_listed_to(_COLLEAGUE_OVER_HTTPS))}


def _offered_that_the_access_table_does_not_decide() -> set[str]:
    deviating: set[str] = set()
    for opted_in in (False, True):
        table = {name: replace(entry, colleague_over_network=opted_in) for name, entry in access.TOOL_ACCESS.items()}
        expected = {
            name
            for name, entry in table.items()
            if entry.tool_class is ToolClass.READ_ANY or (entry.tool_class in _OPTED_IN_CLASSES and opted_in)
        }
        with patch.dict(access.TOOL_ACCESS, table):
            deviating |= _offered_to_a_colleague_over_https() ^ expected
    return deviating


def _server_builds(tree: ast.Module) -> int:
    return sum(
        isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in SERVER_CLASSES
        for node in ast.walk(tree)
    )


def _network_switches(tree: ast.Module, relative: str = "") -> set[str]:
    default_fields = {
        field.target
        for node in tree.body
        if relative == TOOL_DECLARATION_MODULE and isinstance(node, ast.ClassDef) and node.name == "ToolAccess"
        for field in node.body
        if isinstance(field, ast.AnnAssign)
        and isinstance(field.target, ast.Name)
        and field.target.id == "colleague_over_network"
        and isinstance(field.value, ast.Constant)
        and field.value.value is False
    }
    names: set[str] = set()
    for node in ast.walk(tree):
        if node in default_fields:
            continue
        match node:
            case ast.Attribute(attr=name) | ast.keyword(arg=name) | ast.arg(arg=name) | ast.Name(id=name):
                names.add(str(name))
    return names & NETWORK_SWITCH_HOMES.keys()


def test_one_module_builds_the_server_and_builds_it_once() -> None:
    builds = {str(path.relative_to(SRC_DIR)): count for path, tree in src_modules() if (count := _server_builds(tree))}

    assert builds == {SERVER_MODULE: 1}


def test_only_the_homes_of_a_network_switch_read_or_set_it() -> None:
    strays = {
        relative: sorted(stray)
        for path, tree in src_modules()
        for relative in [str(path.relative_to(SRC_DIR))]
        if (stray := {name for name in _network_switches(tree, relative) if relative not in NETWORK_SWITCH_HOMES[name]})
    }

    assert strays == {}


def test_each_home_of_a_network_switch_still_holds_it() -> None:
    held = {
        relative: _network_switches(tree)
        for path, tree in src_modules()
        for relative in [str(path.relative_to(SRC_DIR))]
        if relative in {home for homes in NETWORK_SWITCH_HOMES.values() for home in homes}
    }

    for switch, homes in NETWORK_SWITCH_HOMES.items():
        assert {home for home in homes if switch in held[home]} == homes, switch


def test_the_access_table_alone_decides_which_writes_a_colleague_is_offered_over_https() -> None:
    assert _offered_that_the_access_table_does_not_decide() == set()


def test_the_pin_sees_a_second_write_allowlist_under_any_name() -> None:
    renamed_allowlist = frozenset({"pr_create", "gitlab_issue_note"})

    def carries(self: _Surface, name: str, *, is_read: bool) -> bool:
        return is_read or name in renamed_allowlist

    with patch.object(_Surface, "carries", carries):
        assert _offered_that_the_access_table_does_not_decide() >= {"worktree_teardown", "question_answer"}


def test_the_scan_sees_a_second_builder_and_a_second_switch_in_any_spelling(tmp_path: Path) -> None:
    planted = tmp_path / "planted.py"
    planted.write_text(
        "from mcp.server.mcpserver import MCPServer\n"
        "def build():\n    return MCPServer('second')\n"
        "def serve(access):\n"
        "    if access.colleague_over_network:\n        return build(over_network=True)\n"
        "def allow(*, over_network: bool = False): ...\n",
        encoding="utf-8",
    )
    tree = ast.parse(planted.read_text(encoding="utf-8"))

    assert _server_builds(tree) == 1
    assert _network_switches(tree) == {"colleague_over_network", "over_network"}


def test_the_declaration_may_default_to_false_but_cannot_apply_or_enable_the_switch() -> None:
    disabled = "class ToolAccess:\n    colleague_over_network: bool = False\n"
    enabled = disabled.replace("False", "True")
    checked = disabled + "    def offered(self):\n        return self.colleague_over_network\n"

    assert _network_switches(ast.parse(disabled), TOOL_DECLARATION_MODULE) == set()
    assert _network_switches(ast.parse(enabled), TOOL_DECLARATION_MODULE) == {"colleague_over_network"}
    assert _network_switches(ast.parse(checked), TOOL_DECLARATION_MODULE) == {"colleague_over_network"}
