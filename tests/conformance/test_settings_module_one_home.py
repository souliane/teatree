"""The core Django settings module is named once, by ``teatree.utils.django_bootstrap.SETTINGS_MODULE``."""

import ast
from pathlib import Path

from tests.conformance._src_tree import python_files

SRC = Path(__file__).resolve().parents[2] / "src"
HOME = "teatree/utils/django_bootstrap.py"
SETTINGS_MODULE = "teatree.settings"


def _spellings_outside_the_home(root: Path, home: str = HOME) -> list[str]:
    spelled = []
    for path in python_files(root):
        relative = path.relative_to(root).as_posix()
        if relative == home:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        docstrings = {
            id(node.body[0].value)
            for node in ast.walk(tree)
            if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef)
            and node.body
            and isinstance(node.body[0], ast.Expr)
        }
        spelled.extend(
            f"{relative}:{node.lineno}"
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and node.value == SETTINGS_MODULE and id(node) not in docstrings
        )
    return spelled


def test_no_module_but_the_home_spells_the_core_settings_module() -> None:
    assert _spellings_outside_the_home(SRC) == []


def test_the_scan_sees_a_second_spelling_and_skips_a_docstring(tmp_path: Path) -> None:
    (tmp_path / "planted.py").write_text(
        '"""Mentions teatree.settings in prose."""\n\nenv = {"DJANGO_SETTINGS_MODULE": "teatree.settings"}\n',
        encoding="utf-8",
    )

    assert _spellings_outside_the_home(tmp_path) == ["planted.py:3"]
