"""Only the inbound reader's home, the reply replay and the AskUserQuestion scanner name ``read_inbound`` in code."""

import ast
from pathlib import Path

from tests.conformance._src_tree import python_files

_SRC = Path(__file__).resolve().parents[2] / "src"
_READER = "read_inbound"
_ALLOWED = {
    "teatree/loop/inbound_reading.py",
    "teatree/loop/reply_replay.py",
    "teatree/loop/scanners/askuserquestion_reply.py",
}


def _names_in_code(source: str) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
        elif isinstance(node, ast.alias):
            names.add(node.name.rpartition(".")[2])
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            names.add(node.name)
    return names


def _modules_naming_the_reader(root: Path) -> set[str]:
    return {
        path.relative_to(root).as_posix()
        for path in python_files(root)
        if _READER in (source := path.read_text(encoding="utf-8")) and _READER in _names_in_code(source)
    }


def test_only_the_three_known_modules_name_the_reader() -> None:
    assert _modules_naming_the_reader(_SRC) == _ALLOWED


def test_a_planted_fourth_importer_is_seen(tmp_path: Path) -> None:
    planted = tmp_path / "teatree" / "loop" / "fourth_reader.py"
    planted.parent.mkdir(parents=True)
    planted.write_text("from teatree.loop.inbound_reading import read_inbound\n", encoding="utf-8")

    assert _modules_naming_the_reader(tmp_path) == {"teatree/loop/fourth_reader.py"}


def test_a_mention_in_a_docstring_is_not_code(tmp_path: Path) -> None:
    (tmp_path / "prose.py").write_text('"""Routed after read_inbound reads it."""\n', encoding="utf-8")

    assert _modules_naming_the_reader(tmp_path) == set()
