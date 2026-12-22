"""Every name the box's database stores still resolves in the code, or carries a tombstone saying it is gone.

A removed task path leaves queued results the worker cannot run, a removed loop leaves a row the scheduler
reads as live, and a removed setting leaves a row an operator surface lists as a control. So a removal that
strands one of `deployed_stored_names.toml` must tombstone it in the same change.
"""

import tomllib
from pathlib import Path

import pytest
from django.tasks import Task
from django.utils.module_loading import import_string

import teatree
from teatree.config.stored_row_health import stored_row_kind
from teatree.core.models.loop import REMOVED_LOOP_NAMES
from teatree.loops.registry import iter_loops

_STORED = tomllib.loads(
    (Path(__file__).parents[1] / "fixtures" / "moved" / "deployed_stored_names.toml").read_text(encoding="utf-8")
)
_SRC = Path(teatree.__file__).resolve().parent
_DECLARED_KEYS = _SRC / "config" / "declared_keys.txt"
#: Loops whose rows the migrations up to the last SQLite state deleted.
_REMOVED_BY_THE_SQLITE_CHAIN = frozenset(
    {"memory_skim", "audit", "eval_local", "ci_eval_heal", "outer_loop", "forge_poll", "weekly_post"}
)


def _retired_setting_keys() -> set[str]:
    lines = _DECLARED_KEYS.read_text(encoding="utf-8").splitlines()
    return {line.split(" ", 2)[1] for line in lines if line.startswith(("RETIRED ", "RENAMED "))}


def task_path_resolves(path: str) -> bool:
    try:
        return isinstance(import_string(path), Task)
    except ImportError:
        return False


def loop_resolves(name: str) -> bool:
    return name in {loop.name for loop in iter_loops()} or name in _REMOVED_BY_THE_SQLITE_CHAIN | REMOVED_LOOP_NAMES


def setting_key_resolves(key: str) -> bool:
    return not stored_row_kind(key).startswith("unknown") or key in _retired_setting_keys()


@pytest.mark.parametrize(
    ("kind", "resolves"),
    [("task_paths", task_path_resolves), ("loops", loop_resolves), ("setting_keys", setting_key_resolves)],
)
def test_every_stored_name_resolves_or_is_tombstoned(kind: str, resolves: object) -> None:
    assert len(_STORED[kind]) > 20
    assert [name for name in _STORED[kind] if not resolves(name)] == []


def test_a_name_nothing_defines_is_named_unresolved() -> None:
    assert not task_path_resolves("teatree.core.tasks.no_such_task")
    assert not task_path_resolves("teatree.core.tasks.logging")
    assert not loop_resolves("no_such_loop")
    assert not setting_key_resolves("no_such_setting_key")


def test_a_tombstone_resolves_a_name_the_code_no_longer_defines() -> None:
    assert loop_resolves("forge_poll")
    assert setting_key_resolves("admission_settle_seconds")
