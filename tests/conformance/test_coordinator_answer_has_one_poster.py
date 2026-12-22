"""A run's answer reaches Slack through one poster, ``agents/owner_answer.py``, called by its two delivery homes."""

import ast
from pathlib import Path

from tests.conformance._src_tree import SRC_DIR, python_files

_POSTS = frozenset({"post_reply", "post_as_bot"})
_DELIVERY_HOMES = {"agents/reactive_envelope_recorders.py", "mcp/coordinator_reply_tool.py"}


def _calls(root: Path, names: frozenset[str]) -> set[str]:
    return {
        str(path.relative_to(root))
        for path in python_files(root)
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Call)
        and (node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")) in names
    }


def test_only_the_poster_posts_to_slack_from_an_agent_run() -> None:
    assert _calls(SRC_DIR / "agents", _POSTS) == {"owner_answer.py"}


def test_only_the_delivery_home_calls_the_poster() -> None:
    assert _calls(SRC_DIR, frozenset({"post_owner_answer"})) == _DELIVERY_HOMES


def test_the_scan_sees_a_second_poster(tmp_path: Path) -> None:
    (tmp_path / "owner_answer.py").write_text("backend.post_reply(channel=c, ts=t, text=x)\n", encoding="utf-8")
    (tmp_path / "turn_end.py").write_text("egress.post_as_bot(channel=c, text=x)\n", encoding="utf-8")
    (tmp_path / "pattern.py").write_text('BANNED = r"chat_postMessage|post_reply"\n', encoding="utf-8")

    assert _calls(tmp_path, _POSTS) == {"owner_answer.py", "turn_end.py"}
