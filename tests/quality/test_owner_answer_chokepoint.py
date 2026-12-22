"""Fitness function: an agent's answer to the owner reaches Slack only through ``post_owner_answer``.

The turn end and the result recorder both deliver a coordinator answer. The send-once guard lives in the one
poster, so a second agent-side ``post_reply`` call, or a second definition of the poster, would post the same
answer twice again. Each check carries an anti-vacuity control.
"""

import ast
from pathlib import Path

_SRC = Path(__file__).resolve().parents[2] / "src" / "teatree"
_AGENTS = _SRC / "agents"
_HOME = _AGENTS / "owner_answer.py"
_POSTER = "post_owner_answer"


def _calls_post_reply(source: str) -> bool:
    return any(
        isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "post_reply"
        for node in ast.walk(ast.parse(source))
    )


def _defines(source: str, name: str) -> bool:
    return any(
        isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name == name
        for node in ast.walk(ast.parse(source))
    )


class TestOneAgentSideSlackReplyPoster:
    def test_only_the_owner_answer_module_posts_a_reply_from_the_agents_package(self) -> None:
        offenders = [
            path.relative_to(_SRC).as_posix()
            for path in sorted(_AGENTS.rglob("*.py"))
            if path != _HOME and _calls_post_reply(path.read_text(encoding="utf-8"))
        ]

        assert offenders == []

    def test_the_home_module_does_post(self) -> None:
        assert _calls_post_reply(_HOME.read_text(encoding="utf-8"))

    def test_the_checker_flags_a_second_poster(self) -> None:
        assert _calls_post_reply("backend.post_reply(channel='C', ts='1.0', text='again')\n")


class TestThePosterIsDefinedOnce:
    def test_post_owner_answer_has_one_definition(self) -> None:
        homes = [
            path.relative_to(_SRC).as_posix()
            for path in sorted(_SRC.rglob("*.py"))
            if _defines(path.read_text(encoding="utf-8"), _POSTER)
        ]

        assert homes == ["agents/owner_answer.py"]

    def test_the_checker_finds_a_definition(self) -> None:
        assert _defines(f"def {_POSTER}(task, text):\n    return True\n", _POSTER)
