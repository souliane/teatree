"""The wording screen's listed code names and its one reader of rendered code each live in one place."""

import ast
from pathlib import Path

from teatree.core.review.outbound_wording import _SENSITIVE_CODE_NAMES
from tests.conformance._src_tree import REPO_ROOT, parsed_file, python_files

SRC = REPO_ROOT / "src"
HOME = "teatree/core/review/outbound_wording.py"
_COLLECTIONS = (ast.Set, ast.List, ast.Tuple)


def _lists_a_name(node: ast.AST) -> bool:
    return isinstance(node, _COLLECTIONS) and any(
        isinstance(element, ast.Constant) and element.value in _SENSITIVE_CODE_NAMES for element in node.elts
    )


def _second_lists(root: Path) -> list[str]:
    found = []
    for path in python_files(root):
        relative = path.relative_to(root).as_posix()
        if relative != HOME:
            lines = sorted({node.lineno for node in ast.walk(parsed_file(path)) if _lists_a_name(node)})
            found += [f"{relative}:{line}" for line in lines]
    return found


def _backtick_patterns(path: Path) -> list[int]:
    """Lines of every ``re`` call in *path* whose pattern reads a backtick: each is a reader of code spans."""
    return sorted(
        {
            node.lineno
            for node in ast.walk(parsed_file(path))
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "re"
            and any(
                isinstance(part, ast.Constant) and isinstance(part.value, str) and "`" in part.value
                for argument in node.args
                for part in ast.walk(argument)
            )
        }
    )


def test_no_module_but_the_home_lists_a_sensitive_code_name() -> None:
    assert _second_lists(SRC) == []


def test_the_scan_sees_a_second_list(tmp_path: Path) -> None:
    (tmp_path / "second.py").write_text(
        'NAMES = frozenset({"gitleaks", "other"})\nJOBS = ["security-scan"]\nMARKER = "gitleaks" + ":allow"\n',
        encoding="utf-8",
    )

    assert _second_lists(tmp_path) == ["second.py:1", "second.py:2"]


def test_the_home_has_one_reader_of_rendered_code() -> None:
    assert len(_backtick_patterns(SRC / HOME)) == 1


def test_the_scan_sees_a_second_reader(tmp_path: Path) -> None:
    second = tmp_path / "second.py"
    second.write_text(
        'import re\nA = re.compile(r"(`+).+?\\1")\nB = re.sub(r"`[^`]*`", " ", text)\nC = re.compile(r"[a-z]+")\n',
        encoding="utf-8",
    )

    assert _backtick_patterns(second) == [2, 3]
