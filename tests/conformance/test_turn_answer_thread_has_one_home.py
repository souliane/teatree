"""Where a coordinator turn's answer is posted is decided by ``turn_answer_thread`` only: under the message it answers.

A turn no owner message started carries ``UNASKED_TURN`` from where it starts, so it can never be taken for the task's
first turn, whose answer goes under the message the task began with; a top-level answer is built in that home alone.
"""

import ast

from tests.conformance._src_tree import SRC_DIR, parsed_file, python_files

AGENTS = SRC_DIR / "agents"
HOME = "coordinator_session.py"


def _calls_named(tree: ast.AST, name: str) -> list[ast.Call]:
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and (
            (isinstance(node.func, ast.Attribute) and node.func.attr == name)
            or (isinstance(node.func, ast.Name) and node.func.id == name)
        )
    ]


def _ends_a_turn_with_no_command(call: ast.Call) -> bool:
    return len(call.args) < 2 or (isinstance(call.args[1], ast.Constant) and call.args[1].value == "")


def _builds_a_top_level_answer(tree: ast.AST) -> bool:
    return any(isinstance(call.func, ast.Attribute) for call in _calls_named(tree, "top_level"))


def test_no_later_turn_ends_with_no_command_id() -> None:
    ends = [
        (path.name, call)
        for path in sorted(AGENTS.glob("*.py"))
        for call in _calls_named(parsed_file(path), "on_turn_end")
    ]

    assert ends
    assert [name for name, call in ends if _ends_a_turn_with_no_command(call)] == []


def test_the_usage_limit_salvage_names_the_turn_it_answers() -> None:
    salvages = [
        call
        for path in sorted(AGENTS.glob("*.py"))
        for call in _calls_named(parsed_file(path), "deliver_written_answer")
    ]

    assert salvages
    assert all(len(call.args) == 3 for call in salvages)


def test_every_turn_a_live_session_starts_names_its_command() -> None:
    starts = _calls_named(parsed_file(AGENTS / "live_control.py"), "_start_turn")

    assert starts
    assert all(len(call.args) == 3 for call in starts)


def test_only_the_home_posts_an_answer_top_level() -> None:
    builders = {path.name for path in python_files(SRC_DIR) if _builds_a_top_level_answer(parsed_file(path))}

    assert builders == {HOME}


def test_the_rules_see_planted_second_routes() -> None:
    (ended,) = _calls_named(ast.parse("budget.on_turn_end(outcome, '')"), "on_turn_end")

    assert _ends_a_turn_with_no_command(ended)
    assert _builds_a_top_level_answer(ast.parse("thread = AnswerThread.top_level(channel)"))
