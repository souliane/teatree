"""A receipt to an admin's thread is worded in ``loop/slack_answer/receipt_text.py`` only, never as ``Task <n>``."""

import ast

from teatree.loop.slack_answer.receipt_text import receipt_sentence, session_state
from tests.conformance._src_tree import SRC_DIR, python_files

_SLACK_ANSWER = SRC_DIR / "loop" / "slack_answer"


def _task_number_texts(tree: ast.AST) -> list[int]:
    found: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.JoinedStr) or len(node.values) < 2:
            continue
        head, value = node.values[0], node.values[1]
        if (
            isinstance(head, ast.Constant)
            and str(head.value).endswith("Task ")
            and isinstance(value, ast.FormattedValue)
        ):
            found.append(node.lineno)
    return found


def test_no_slack_answer_module_words_a_reply_as_task_and_its_number() -> None:
    offenders = [
        f"{path.relative_to(SRC_DIR)}:{line}"
        for path in python_files(_SLACK_ANSWER)
        for line in _task_number_texts(ast.parse(path.read_text(encoding="utf-8")))
    ]
    assert offenders == []


def test_the_scan_sees_a_task_number_reply() -> None:
    assert _task_number_texts(ast.parse('f"Task {pk}: queued."')) == [1]


def test_a_receipt_names_no_internal_code() -> None:
    assert receipt_sentence("duplicate_mismatch") == (
        "Your message: a different message already used its message id, so it was not passed on."
    )
    assert "_" not in receipt_sentence("some_new_outcome")
    assert session_state("waiting_input", 3) == "Your message: the task is waiting input, after 3 tool calls."
