"""The words a task's next run is briefed with are read in one place: ``SessionCommand.words_for_the_next_run``."""

import ast

from tests.conformance._src_tree import SRC_DIR, src_modules

HOME = "core/models/thread_binding.py"
#: Flips the queued words of a run that was recorded to taken: a write, never a brief.
WRITERS = frozenset({"agents/attempt_recorder.py"})


_SELECTORS = frozenset({"filter", "exclude", "Q"})


def _name(func: ast.expr) -> str:
    return func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""


def _selects_queued_words(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.Call)
        and _name(node.func) in _SELECTORS
        and any(
            keyword.arg == "outcome" and isinstance(keyword.value, ast.Constant) and keyword.value.value == "queued"
            for keyword in node.keywords
        )
        for node in ast.walk(tree)
    )


def test_only_the_home_selects_the_words_queued_for_a_tasks_next_run() -> None:
    selecting = {path.relative_to(SRC_DIR).as_posix() for path, tree in src_modules() if _selects_queued_words(tree)}

    assert selecting - WRITERS == {HOME}


def test_the_brief_and_compaction_read_only_the_shared_directions() -> None:
    readers = {"agents/prompt.py", "agents/runner_heartbeat.py"}
    for path in readers:
        tree = ast.parse((SRC_DIR / path).read_text())
        calls = {ast.unparse(node.func) for node in ast.walk(tree) if isinstance(node, ast.Call)}
        assert "SessionCommand.words_for_the_next_run" in calls
        assert not any(name.startswith("SessionCommand.objects.") for name in calls)
        assert not any(isinstance(node, ast.Attribute) and node.attr == "session_commands" for node in ast.walk(tree))


def test_live_steers_queued_turns_and_the_resume_reader_share_the_direction_formatter() -> None:
    for path, methods in {
        "agents/live_control.py": {"_remember", "start_queued_turn"},
        HOME: {"words_for_the_next_run"},
    }.items():
        tree = ast.parse((SRC_DIR / path).read_text())
        formatted = {
            node.name
            for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
            and any(isinstance(call, ast.Call) and _name(call.func) == "direction_with_id" for call in ast.walk(node))
        }
        assert methods <= formatted
