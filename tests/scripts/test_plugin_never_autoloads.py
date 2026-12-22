"""The plugin never puts a skill in front of a session on its own: a session opts in only by loading ``/t3:interactive``.

The interactive skill is an opt-in for the session, never loaded automatically.
So no plugin manifest carries an ``autoload`` hook, no SessionStart directive loads it, and engagement holds no
demand for the platform skill.
"""

import ast
import re
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
_MANIFESTS = (".claude-plugin/plugin.json", "hooks/factory-hooks.json", ".mcp.json")
_AUTOLOAD = re.compile(r"autoload", re.IGNORECASE)


def test_no_plugin_manifest_mentions_autoload() -> None:
    offenders = [name for name in _MANIFESTS if _AUTOLOAD.search((_ROOT / name).read_text("utf-8"))]
    assert offenders == []


def test_the_session_start_directive_is_gone() -> None:
    assert not (_ROOT / "scripts/hooks/autoload_skill_directive.py").exists()


def test_engagement_demands_no_skill() -> None:
    tree = ast.parse((_ROOT / "hooks/scripts/engagement.py").read_text("utf-8"))
    names = {node.name for node in tree.body if isinstance(node, ast.FunctionDef)}
    names |= {
        target.id
        for node in tree.body
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    assert not names & {"autoload_skill_demand", "PLATFORM_SKILL"}
