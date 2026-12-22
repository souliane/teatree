"""A test replaces ``time.sleep`` through ``tests/_scoped_sleep.py`` alone."""

import ast
import threading
import time
from pathlib import Path

from tests._scoped_sleep import sleep_recorded
from tests.conformance._src_tree import REPO_ROOT, python_files

HOME = "tests/_scoped_sleep.py"
_TEST_ROOTS = ("tests",)


def _is_the_time_module(node: ast.expr) -> bool:
    return (isinstance(node, ast.Name) and node.id == "time") or (
        isinstance(node, ast.Attribute) and node.attr == "time"
    )


def _names_time_sleep(node: ast.expr) -> bool:
    return (
        isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value.split(".")[-2:] == ["time", "sleep"]
    )


def _replaces_sleep_for_every_thread(node: ast.AST) -> bool:
    if isinstance(node, ast.Assign):
        return any(
            isinstance(target, ast.Attribute) and target.attr == "sleep" and _is_the_time_module(target.value)
            for target in node.targets
        )
    if not isinstance(node, ast.Call) or not node.args:
        return False
    by_name = _names_time_sleep(node.args[0])
    by_object = (
        len(node.args) > 1
        and _is_the_time_module(node.args[0])
        and isinstance(node.args[1], ast.Constant)
        and node.args[1].value == "sleep"
    )
    return by_name or by_object


def _modules_replacing_sleep(repo: Path) -> set[str]:
    return {
        relative
        for root in _TEST_ROOTS
        for path in python_files(repo / root)
        if (relative := path.relative_to(repo).as_posix()) != HOME
        and any(_replaces_sleep_for_every_thread(node) for node in ast.walk(ast.parse(path.read_text("utf-8"))))
    }


def test_no_test_replaces_sleep_for_every_thread() -> None:
    assert _modules_replacing_sleep(REPO_ROOT) == set()


def test_each_spelling_of_a_process_wide_replacement_is_seen(tmp_path: Path) -> None:
    spellings = {
        "by_module_path.py": 'patch("pkg.mod.time.sleep")\n',
        "bare.py": 'monkeypatch.setattr("time.sleep", waited.append)\n',
        "by_object.py": 'patch.object(time, "sleep")\n',
        "by_module_attribute.py": 'monkeypatch.setattr(mod.time, "sleep", lambda _s: None)\n',
        "assigned.py": "time.sleep = lambda _s: None\n",
        "own_name.py": 'patch("pkg.mod.sleep")\n',
    }
    (tmp_path / "tests").mkdir()
    for name, source in spellings.items():
        (tmp_path / "tests" / name).write_text(source)

    assert _modules_replacing_sleep(tmp_path) == {f"tests/{name}" for name in spellings if name != "own_name.py"}


def test_another_threads_sleep_is_not_recorded_and_still_pauses() -> None:
    pauses: list[float] = []

    def foreign_loop() -> None:
        started = time.monotonic()
        time.sleep(0.05)
        pauses.append(time.monotonic() - started)

    with sleep_recorded() as sleep:
        thread = threading.Thread(target=foreign_loop)
        thread.start()
        time.sleep(30)
        thread.join()

    sleep.assert_called_once_with(30)
    assert pauses[0] >= 0.05
