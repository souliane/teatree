"""Shipped hook and skill pin contracts across their consumer surfaces."""

import json
import re
from collections import Counter
from pathlib import Path

from teatree.llm.builtin_tools import KNOWN_HOOK_MATCHER_TOOLS

ROOT = Path(__file__).resolve().parents[2]


def _matchers(event: str) -> set[str]:
    manifest = json.loads((ROOT / "hooks/factory-hooks.json").read_text(encoding="utf-8"))
    return {entry["matcher"] for entry in manifest["hooks"][event] if entry.get("matcher") != "*"}


def test_task_list_tools_are_registered_in_post_tool_matcher() -> None:
    matchers = _matchers("PostToolUse")
    assert any({"TaskCreate", "TaskUpdate"} <= set(matcher.split("|")) for matcher in matchers)


def test_documented_pre_tool_matchers_equal_shipped_matchers() -> None:
    doc = (ROOT / "hooks/CLAUDE.md").read_text(encoding="utf-8")
    claim = re.search(r"registered PreToolUse matchers are (.*?), so the `PreToolUse` dispatch arm", doc)
    assert claim is not None
    assert set(re.findall(r"`([^`]+)`", claim.group(1))) == _matchers("PreToolUse")


def test_optional_glab_matcher_is_documented_as_dormant() -> None:
    services = json.loads((ROOT / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]
    assert "glab" not in services
    doc = (ROOT / "hooks/CLAUDE.md").read_text(encoding="utf-8")
    assert "reserved for an optional glab MCP server" in doc


def test_configuration_has_one_per_overlay_heading() -> None:
    doc = (ROOT / "docs/blueprint/configuration.md").read_text(encoding="utf-8")
    headings = Counter(re.findall(r"^#{2,6} (.+)$", doc, re.MULTILINE))
    assert all(count == 1 for count in headings.values())
    assert {"10.1.1 Per-Overlay Setting Overrides"} <= headings.keys()


def test_owned_repo_approval_documentation_names_private_registry() -> None:
    for name in (
        "docs/blueprint/backends-and-sync.md",
        "skills/rules/references/publishing-mode-doctrine.md",
    ):
        text = (ROOT / name).read_text(encoding="utf-8")
        lines = [line for line in text.splitlines() if "require_owned_repo_approval" in line]
        assert lines
        assert any("private DB `ConfigSetting` store" in line for line in lines), name


def test_eval_readme_describes_generated_promotion_artifact() -> None:
    doc = " ".join((ROOT / "evals/README.md").read_text(encoding="utf-8").split())
    assert "dream umbrella ticket" in doc
    assert "promoted_drift.yaml" in doc
    assert "_fail.stream.jsonl" in doc
    assert "_pass.stream.jsonl" in doc
    assert "does not write into the running installation" in doc


def test_hooks_only_name_known_literal_tools() -> None:
    assert "TodoWrite" not in KNOWN_HOOK_MATCHER_TOOLS
    for event in ("PreToolUse", "PostToolUse"):
        for matcher in _matchers(event):
            if matcher.removeprefix("^").startswith("mcp__"):
                continue
            assert set(matcher.split("|")) <= KNOWN_HOOK_MATCHER_TOOLS, (event, matcher)
