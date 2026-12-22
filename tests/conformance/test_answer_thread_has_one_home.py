"""Where an answer to a Slack message is posted is decided by ``WorkOrigin.answer_root`` only: its own thread."""

import ast

from tests.conformance._src_tree import SRC_DIR

SLACK_ANSWER = SRC_DIR / "loop" / "slack_answer"
HOME = "orchestration.py"
NOT_AN_ANSWER_TARGET = frozenset({"stop_queue.py", "priority_directive.py"})
_THREAD_FIELDS = frozenset({"thread_ts", "thread_root"})


def _picks_a_thread(tree: ast.AST) -> list[int]:
    return [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.BoolOp)
        and isinstance(node.op, ast.Or)
        and isinstance(node.values[0], ast.Attribute)
        and node.values[0].attr in _THREAD_FIELDS
    ]


def test_only_the_home_picks_the_thread_an_answer_goes_to() -> None:
    pickers = {
        path.name: lines
        for path in SLACK_ANSWER.glob("*.py")
        if (lines := _picks_a_thread(ast.parse(path.read_text(encoding="utf-8"))))
    }

    assert set(pickers) - NOT_AN_ANSWER_TARGET == {HOME}
    assert len(pickers[HOME]) == 1
