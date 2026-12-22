"""A deferral has one way in: a second module that files an obligation or a session to-do row fails here."""

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent.parent / "src" / "teatree"
SESSION_ROW_WRITERS = {"add", "create", "get_or_create", "update_or_create", "bulk_create"}


def _dotted(node: ast.expr) -> str:
    if isinstance(node, ast.Attribute):
        return f"{_dotted(node.value)}.{node.attr}"
    return node.id if isinstance(node, ast.Name) else ""


def _calls() -> list[tuple[str, str]]:
    return [
        (path.relative_to(SRC).as_posix(), _dotted(node.func))
        for path in SRC.rglob("*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Call)
    ]


def _where(matches) -> set[str]:
    return {path for path, name in _calls() if matches(name)}


def test_one_function_files_an_obligation_and_everything_else_goes_through_it() -> None:
    assert _where(lambda name: name.endswith(".create_obligation")) == {"owner_asks/obligations.py"}
    assert _where(lambda name: name == "raise_obligation") == {
        "owner_asks/coordinator_watch.py",
        "owner_asks/obligations.py",
    }


def test_the_session_todo_list_is_written_only_by_the_session_command() -> None:
    written_by = _where(
        lambda name: name.startswith("SessionTodo.objects.") and name.rsplit(".", 1)[-1] in SESSION_ROW_WRITERS
    )

    assert written_by == {"core/management/commands/session.py"}
