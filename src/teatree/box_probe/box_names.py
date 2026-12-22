"""The names box rows store, set against the names the running code knows.

A row outlives the code that wrote its name: a renamed loop, a retired setting, a moved task or an uninstalled
overlay leaves rows nothing reads. Every read is an aggregate SELECT, and a table that cannot be read is named.
"""

import dataclasses
from collections import Counter
from collections.abc import Callable
from itertools import starmap

from django.db import DatabaseError
from django.db.models import Count, Model
from django.tasks import Task
from django.utils.module_loading import import_string
from django_tasks_db.models import DBTaskResult

from teatree.config.stored_row_health import internal_state_key, stored_row_kind
from teatree.core.models import ConfigSetting, Loop, LoopState, Session, Ticket, Worktree
from teatree.core.overlay_loader import get_all_overlays
from teatree.loops.registry import iter_loops


@dataclasses.dataclass(frozen=True, slots=True)
class StoredName:
    name: str
    rows: int
    known: bool


@dataclasses.dataclass(frozen=True, slots=True)
class NameKind:
    kind: str
    names: tuple[StoredName, ...] = ()
    unreadable: str = ""

    @property
    def unknown(self) -> tuple[StoredName, ...]:
        return tuple(name for name in self.names if not name.known)

    @classmethod
    def read(cls, kind: str, reader: Callable[[], list[StoredName]]) -> "NameKind":
        try:
            names = reader()
        except DatabaseError as exc:
            return cls(kind, unreadable=f"{type(exc).__name__}: {exc}")
        return cls(kind, tuple(sorted(names, key=lambda stored: stored.name)))


def _counted(known: Callable[[str], bool], *columns: tuple[type[Model], str]) -> list[StoredName]:
    counts: Counter[str] = Counter()
    for model, field in columns:
        for row in model.objects.exclude(**{field: ""}).order_by().values(field).annotate(rows=Count("pk")):
            counts[row[field]] += row["rows"]
    return [StoredName(name, rows, known(name)) for name, rows in counts.items()]


def _loop_names() -> list[StoredName]:
    return _counted({loop.name for loop in iter_loops()}.__contains__, (Loop, "name"), (LoopState, "name"))


def _setting_names() -> list[StoredName]:
    overlays = set(get_all_overlays())
    return [
        StoredName(
            f"{scope}:{key}" if scope else key,
            1,
            (not scope or scope in overlays) and (not stored_row_kind(key) or internal_state_key(key) is not None),
        )
        for scope, key in ConfigSetting.objects.order_by().values_list("scope", "key")
    ]


def _is_task(path: str) -> bool:
    try:
        return isinstance(import_string(path), Task)
    except ImportError:
        return False


def _task_names() -> list[StoredName]:
    return _counted(_is_task, (DBTaskResult, "task_path"))


def _overlay_names() -> list[StoredName]:
    return _counted(
        set(get_all_overlays()).__contains__, (Ticket, "overlay"), (Worktree, "overlay"), (Session, "overlay")
    )


_READERS: tuple[tuple[str, Callable[[], list[StoredName]]], ...] = (
    ("loop", _loop_names),
    ("setting", _setting_names),
    ("task", _task_names),
    ("overlay", _overlay_names),
)


def snapshot() -> tuple[NameKind, ...]:
    return tuple(starmap(NameKind.read, _READERS))
