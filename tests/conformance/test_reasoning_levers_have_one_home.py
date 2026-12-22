"""Whether a model takes the thinking and effort levers has one home: ``model_tiering.reasoning_levers``.

A module that sends a lever (an ``effort`` or ``thinking`` keyword to ``ClaudeAgentOptions``, or an effort or
thinking model setting) asks that function, and only its home decides by the Haiku family. So a configured
Haiku 4.5 gets no effort on any lane, and a second rule cannot come back unseen.
"""

import ast

from tests.conformance._src_tree import calling_sites, defining_sites, every_src_module

HOME = "teatree/agents/model_tiering.py"
#: Every module that sends a reasoning lever. A new one asks the home and joins this list.
SENDERS = frozenset(
    {
        "teatree/agents/_runner_options.py",
        "teatree/agents/pydantic_ai_config.py",
        "teatree/eval/api_runner.py",
        "teatree/eval/pydantic_ai_runner.py",
    }
)
_OPTION_LEVERS = frozenset({"effort", "thinking"})
_SETTING_LEVERS = frozenset({"anthropic_effort", "anthropic_thinking", "openai_reasoning_effort"})
_MATCHING_CALLS = frozenset({"compile", "search", "match", "fullmatch", "startswith", "endswith"})


def _called(node: ast.Call) -> str:
    func = node.func
    return func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""


def _is_lever_setting(node: ast.expr | None) -> bool:
    return isinstance(node, ast.Constant) and node.value in _SETTING_LEVERS


def _sends_a_lever(tree: ast.Module) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            levers = _OPTION_LEVERS if _called(node) == "ClaudeAgentOptions" else _SETTING_LEVERS
            if any(keyword.arg in levers for keyword in node.keywords):
                return True
        if isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Store) and _is_lever_setting(node.slice):
            return True
        if isinstance(node, ast.Dict) and any(_is_lever_setting(key) for key in node.keys):
            return True
    return False


def _names_haiku(node: ast.AST) -> bool:
    return any(
        isinstance(child, ast.Constant) and isinstance(child.value, str) and "haiku" in child.value.lower()
        for child in ast.walk(node)
    )


def _decides_by_haiku(tree: ast.Module) -> bool:
    """A comparison or a match against a string naming Haiku."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Compare) and any(_names_haiku(side) for side in (node.left, *node.comparators)):
            return True
        if isinstance(node, ast.Call) and _called(node) in _MATCHING_CALLS and any(map(_names_haiku, node.args)):
            return True
    return False


def test_the_modules_that_send_a_lever_are_the_known_ones() -> None:
    assert {path for path, tree in every_src_module() if _sends_a_lever(tree)} == SENDERS


def test_every_module_that_sends_a_lever_asks_the_home() -> None:
    assert SENDERS - set(calling_sites("reasoning_levers")) == set()


def test_only_the_home_decides_by_the_haiku_family() -> None:
    assert [path for path, tree in every_src_module() if _decides_by_haiku(tree)] == [HOME]


def test_the_answer_is_defined_once() -> None:
    assert defining_sites("reasoning_levers") == [HOME]
