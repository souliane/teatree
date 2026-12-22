"""Whether a Slack event is an ``app_mention`` is decided in one place: ``slack_dm_recorder.is_app_mention``."""

import ast
import inspect
from pathlib import Path

from teatree.loop.scanners import slack_dm_recorder
from tests.conformance._src_tree import python_files

SRC = Path(__file__).resolve().parents[2] / "src"
_HOME_SOURCE, _HOME_FIRST = inspect.getsourcelines(slack_dm_recorder.is_app_mention)
HOME = (Path(slack_dm_recorder.__file__).resolve(), range(_HOME_FIRST, _HOME_FIRST + len(_HOME_SOURCE)))


def _compares_to_app_mention(node: ast.AST) -> bool:
    if not isinstance(node, ast.Compare):
        return False
    operands = [node.left, *node.comparators]
    return any(isinstance(operand, ast.Constant) and operand.value == "app_mention" for operand in operands)


def _checks_outside_the_home(root: Path, home: tuple[Path, range] = HOME) -> list[str]:
    found = []
    for path in python_files(root):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if _compares_to_app_mention(node):
                where = f"{path.relative_to(root)}:{node.lineno}"
                if path.resolve() != home[0] or node.lineno not in home[1]:
                    found.append(where)
    return found


def test_no_other_module_spells_the_app_mention_check() -> None:
    assert _checks_outside_the_home(SRC) == []


def test_the_scan_sees_a_second_spelling(tmp_path: Path) -> None:
    (tmp_path / "planted.py").write_text(
        'def f(event):\n    return event.get("type") == "app_mention"\n', encoding="utf-8"
    )

    assert _checks_outside_the_home(tmp_path) == ["planted.py:2"]


def test_the_home_file_excuses_only_the_home_function(tmp_path: Path) -> None:
    planted = tmp_path / "planted.py"
    planted.write_text(
        'def is_app_mention(event):\n    return event.get("type") == "app_mention"\n\n\n'
        'def g(event):\n    return event.get("type") == "app_mention"\n',
        encoding="utf-8",
    )

    assert _checks_outside_the_home(tmp_path, home=(planted.resolve(), range(1, 3))) == ["planted.py:6"]
