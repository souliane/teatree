"""A process that serves several runs at once writes none of a run's values into its own environment or directory.

What belongs to one run travels in the :mod:`teatree.utils.env` scope. A write to the process's own would be seen by
whatever reads it from every other run, so each writer is listed with why that is safe: the dispatch spawn window
only takes ``GIT_*`` and ``VIRTUAL_ENV`` away while a child starts, and a served run reads its own scope.
"""

import ast
from collections.abc import Iterator
from pathlib import Path

from tests.conformance._src_tree import REPO_ROOT, parsed_file, python_files

SRC = REPO_ROOT / "src"
OVERLAY_PIN_HOME = "teatree/utils/overlay_pin.py"
PIN_NAME = "T3_OVERLAY_NAME"
SPAWN_WINDOW = "teatree/agents/_runner_env.py"
PROCESS_WIDE_HELPERS = frozenset({"patched_environ", "git_env_hermetic"})

_SERVER_ENTRY = "a server's or the CLI's own entry point, before it serves anything"
_CLI_PROCESS = "the CLI process, before it starts a thread"
_EVALUATION = "an evaluation process only"
WRITERS = {
    "teatree/__main__.py": _SERVER_ENTRY,
    "teatree/forge_writer/wsgi.py": _SERVER_ENTRY,
    "teatree/webhook_receiver/wsgi.py": _SERVER_ENTRY,
    "teatree/wsgi.py": _SERVER_ENTRY,
    "teatree/cli/command_tree.py": "pins the render width while the CLI reference is generated, then restores it",
    "teatree/utils/django_bootstrap.py": "defaults the settings module before Django starts",
    "teatree/cli/eval/app_helpers.py": _CLI_PROCESS,
    "teatree/cli/overlay.py": _CLI_PROCESS,
    "teatree/ops/management/commands/measure_identity_read.py": "a measurement run from the CLI",
    "teatree/llm/credentials.py": _EVALUATION,
    "teatree/eval/regression_corpus_fixtures.py": _EVALUATION,
    "teatree/quality/pytest_resource_contract.py": "a test process only",
    "teatree/core/push/factory_commit_identity.py": (
        "exports the instance's one commit identity, which the entrypoint already exported to a running worker"
    ),
    "teatree/utils/env.py": "patched_environ, which only the dispatch spawn window calls, to take variables away",
    "teatree/utils/git_run.py": "git_env_hermetic, which only that same spawn window calls",
}
_MUTATORS = frozenset({"update", "pop", "setdefault", "clear", "popitem", "__setitem__", "__delitem__"})
_PROCESS_CALLS = frozenset({"putenv", "unsetenv", "chdir"})


def _name(node: ast.expr) -> str:
    return ast.unparse(node)


def _writes_the_process(node: ast.AST) -> bool:
    if isinstance(node, ast.Subscript):
        return _name(node.value) == "os.environ" and isinstance(node.ctx, ast.Store | ast.Del)
    if not isinstance(node, ast.Call):
        return False
    called = _name(node.func)
    if called.startswith("os.environ."):
        return called.removeprefix("os.environ.") in _MUTATORS
    if called.startswith("os."):
        return called.removeprefix("os.") in _PROCESS_CALLS
    return called.endswith("patch.dict") and bool(node.args) and _name(node.args[0]) == "os.environ"


def _reads_the_pin(node: ast.AST) -> bool:
    if isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load):
        key = node.slice
    elif isinstance(node, ast.Call) and node.args and _name(node.func).rsplit(".", 1)[-1] in {"get", "getenv"}:
        key = node.args[0]
    else:
        return False
    return isinstance(key, ast.Constant) and key.value == PIN_NAME


def _calls_a_process_wide_helper(node: ast.AST) -> bool:
    return isinstance(node, ast.Call) and _name(node.func).rsplit(".", 1)[-1] in PROCESS_WIDE_HELPERS


def _files_where(root: Path, matches: object) -> Iterator[str]:
    for path in python_files(root):
        if any(matches(node) for node in ast.walk(parsed_file(path))):
            yield str(path.relative_to(root))


def test_no_module_writes_the_process_environment_or_directory_but_the_listed_ones() -> None:
    writers = set(_files_where(SRC, _writes_the_process))

    assert writers - set(WRITERS) == set()
    assert set(WRITERS) - writers == set(), "a listed writer writes nothing any more: drop its row"


def test_only_the_spawn_window_calls_a_helper_that_rewrites_the_process() -> None:
    assert list(_files_where(SRC, _calls_a_process_wide_helper)) == [SPAWN_WINDOW]


def test_the_overlay_pin_is_read_through_its_home_only() -> None:
    assert [path for path in _files_where(SRC, _reads_the_pin) if path != OVERLAY_PIN_HOME] == []


def test_each_scan_sees_what_it_forbids(tmp_path: Path) -> None:
    planted = {
        "assigns.py": 'import os\nos.environ["A"] = "1"\n',
        "drops.py": 'import os\ndel os.environ["A"]\n',
        "mutates.py": 'import os\nos.environ.update({"A": "1"})\n',
        "moves.py": 'import os\nos.chdir("/tmp")\n',
        "patches.py": 'import os\nwith mock.patch.dict(os.environ, {"A": "1"}):\n    pass\n',
        "reads.py": 'import os\nos.environ.get("A")\nenv = {**os.environ, "T3_OVERLAY_NAME": "x"}\n',
        "pins.py": 'getenv("T3_OVERLAY_NAME")\n',
        "indexes.py": 'import os\nos.environ["T3_OVERLAY_NAME"]\n',
        "helps.py": "with patched_environ({}):\n    pass\n",
    }
    for name, source in planted.items():
        (tmp_path / name).write_text(source, encoding="utf-8")

    assert set(_files_where(tmp_path, _writes_the_process)) == {
        "assigns.py",
        "drops.py",
        "mutates.py",
        "moves.py",
        "patches.py",
    }
    assert set(_files_where(tmp_path, _reads_the_pin)) == {"pins.py", "indexes.py"}
    assert list(_files_where(tmp_path, _calls_a_process_wide_helper)) == ["helps.py"]
