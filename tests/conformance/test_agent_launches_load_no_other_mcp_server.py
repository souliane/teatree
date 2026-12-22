"""Every claude child the factory builds loads only the MCP servers its launch names, so a run pod starts none.

A pod's home carries the plugins, and a launch without ``strict_mcp_config`` starts the server a plugin declares.
"""

import ast
from pathlib import Path

from tests.conformance._src_tree import REPO_ROOT, parsed_file, python_files

SRC = REPO_ROOT / "src"
OPTIONS_CLASS = "ClaudeAgentOptions"


def _launch_options(tree: ast.Module) -> list[ast.Call]:
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", "")) == OPTIONS_CLASS
    ]


def _is_strict(call: ast.Call) -> bool:
    return any(
        keyword.arg == "strict_mcp_config" and isinstance(keyword.value, ast.Constant) and keyword.value.value is True
        for keyword in call.keywords
    )


def _loose_launches(root: Path) -> tuple[int, list[str]]:
    built = [(path, call) for path in python_files(root) for call in _launch_options(parsed_file(path))]
    return len(built), [f"{path.relative_to(root)}:{call.lineno}" for path, call in built if not _is_strict(call)]


def test_every_launch_the_factory_builds_is_strict_about_its_mcp_servers() -> None:
    built, loose = _loose_launches(SRC)

    assert built, "the scan found no launch options at all"
    assert loose == []


def test_the_scan_sees_a_launch_that_is_not_strict(tmp_path: Path) -> None:
    (tmp_path / "launch.py").write_text(
        "ClaudeAgentOptions(max_turns=1)\nsdk.ClaudeAgentOptions(strict_mcp_config=False)\n"
        "ClaudeAgentOptions(strict_mcp_config=True)\n",
        encoding="utf-8",
    )

    assert _loose_launches(tmp_path) == (3, ["launch.py:1", "launch.py:2"])
