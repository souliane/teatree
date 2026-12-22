"""Pin: ONE function sends Slack's ``reactions.add``, and it asks the judge and the presence decision first.

``judge_reaction`` decides what a reaction tells people and whether a recorded event backs it;
``already_said`` decides whether the message already carries it. A second sender could skip either
and put a duplicate, or an unbacked reviewed or approved emoji, on a message.
"""

import ast
from pathlib import Path

from tests.conformance._src_tree import python_files

_SRC = Path(__file__).resolve().parents[2] / "src" / "teatree"
_METHOD = "reactions.add"
_JUDGE = "judge_reaction"
_PRESENCE = "already_said"
_THE_SENDER = "backends/slack/egress.py::add_reaction"


def _names_the_method(node: ast.expr) -> bool:
    if isinstance(node, ast.Constant):
        return node.value == _METHOD
    if isinstance(node, ast.JoinedStr):
        return any(isinstance(part, ast.Constant) and str(part.value).endswith(f"/{_METHOD}") for part in node.values)
    return False


def _sends_a_reaction(function: ast.AST) -> bool:
    return any(
        isinstance(call, ast.Call)
        and any(_names_the_method(arg) for arg in (*call.args, *(k.value for k in call.keywords)))
        for call in ast.walk(function)
    )


def _calls(function: ast.AST, name: str) -> bool:
    for call in ast.walk(function):
        if not isinstance(call, ast.Call):
            continue
        func = call.func
        if (isinstance(func, ast.Name) and func.id == name) or (isinstance(func, ast.Attribute) and func.attr == name):
            return True
    return False


def _reaction_senders() -> dict[str, ast.AST]:
    found: dict[str, ast.AST] = {}
    for path in python_files(_SRC):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and _sends_a_reaction(node):
                found[f"{path.relative_to(_SRC).as_posix()}::{node.name}"] = node
    return found


def test_one_function_sends_every_reaction() -> None:
    assert list(_reaction_senders()) == [_THE_SENDER]


def test_the_sender_asks_the_judge_and_the_presence_decision() -> None:
    sender = _reaction_senders()[_THE_SENDER]

    assert _calls(sender, _JUDGE)
    assert _calls(sender, _PRESENCE)
