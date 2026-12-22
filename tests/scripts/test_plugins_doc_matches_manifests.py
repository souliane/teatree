"""``docs/plugins.md`` lists every hook the factory hook set and the plugin register, every MCP server, nothing else.

The page is written by hand (generated docs are banned). This test only checks it: it rebuilds the identity
of each row (plugin, event, matcher, script) from the manifests and, on a mismatch, prints the rows the page
must carry. The prose cells (purpose, needs, runs on) cannot be derived, so they only have to be filled in.
"""
# test-path: cross-cutting — compares a docs page with the plugin manifests; no src/teatree/ mirror.

import json
import re
from pathlib import Path

from hooks.scripts.foreign_mcp_guard import is_foreign_mcp_tool
from teatree.llm.claude_settings_template import TREE_ROOT_TOKEN

_ROOT = Path(__file__).resolve().parents[2]
_DOC = _ROOT / "docs" / "plugins.md"
_HOOK_MANIFESTS = ("hooks/factory-hooks.json", ".claude-plugin/plugin.json")
_MCP_MANIFESTS = (".mcp.json",)
_RUNNER = "hooks/scripts/run-hook.sh "
_CELL_SPLIT = re.compile(r"(?<!\\)\|")


def _cells(line: str) -> list[str]:
    return [cell.strip().replace("\\|", "|").strip("`") for cell in _CELL_SPLIT.split(line.strip())[1:-1]]


def _doc_rows(sources: tuple[str, ...]) -> list[list[str]]:
    lines = _DOC.read_text(encoding="utf-8").splitlines()
    return [_cells(line) for line in lines if line.startswith("|") and _cells(line)[:1] and _cells(line)[0] in sources]


def _expected_hooks() -> set[tuple[str, str, str, str]]:
    rows = set()
    for name in _HOOK_MANIFESTS:
        for event, entries in json.loads((_ROOT / name).read_text(encoding="utf-8")).get("hooks", {}).items():
            for entry in entries:
                for hook in entry["hooks"]:
                    script = hook["command"].replace(f"{TREE_ROOT_TOKEN}/", "").replace(_RUNNER, "")
                    rows.add((name, event, entry.get("matcher", ""), script))
    return rows


def _declared_mcp_servers() -> set[tuple[str, str, str]]:
    return {
        (name, server, spec["url"])
        for name in _MCP_MANIFESTS
        for server, spec in json.loads((_ROOT / name).read_text(encoding="utf-8"))["mcpServers"].items()
    }


def _table(rows: set[tuple[str, ...]]) -> str:
    return "\n".join("| " + " | ".join(cell.replace("|", "\\|") for cell in row) + " |" for row in sorted(rows))


def test_every_registered_hook_has_one_row_and_no_row_is_stale() -> None:
    expected = _expected_hooks()
    documented = {tuple(row[:4]) for row in _doc_rows(_HOOK_MANIFESTS)}
    assert documented == expected, (
        f"docs/plugins.md hook rows must be (plugin | event | matcher | script):\n{_table(expected)}"
    )


def test_every_mcp_server_has_one_row() -> None:
    expected = _declared_mcp_servers()
    documented = {tuple(row[:3]) for row in _doc_rows(_MCP_MANIFESTS)}
    assert documented == expected, f"docs/plugins.md MCP rows must be (plugin | server | url):\n{_table(expected)}"


def test_every_declared_mcp_server_is_one_the_foreign_mcp_guard_allows() -> None:
    declared = {server for _name, server, _url in _declared_mcp_servers()}

    assert declared
    assert [name for name in declared if is_foreign_mcp_tool(f"mcp__plugin_t3_{name}__ticket_list")] == []


def test_every_row_says_what_it_does_what_it_needs_and_where_it_runs() -> None:
    rows = _doc_rows(_HOOK_MANIFESTS + _MCP_MANIFESTS)
    assert [row for row in rows if not all(row[-3:])] == []
