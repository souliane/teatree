"""Both message-history readers obtain their pages from the common Slack cursor walker."""

import ast
from pathlib import Path


def test_channel_and_thread_history_share_the_page_walker() -> None:
    root = Path(__file__).resolve().parents[2] / "src/teatree/backends/slack"
    for filename in ("web_reads.py", "dm_history.py"):
        tree = ast.parse((root / filename).read_text(encoding="utf-8"))
        names = {
            node.func.id for node in ast.walk(tree) if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        }
        assert "walk_pages" in names, filename
        assert not any(isinstance(node, ast.FunctionDef) and node.name == "walk_pages" for node in ast.walk(tree))
