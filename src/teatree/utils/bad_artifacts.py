"""Quarantine corrupt dumps and snapshots in the selected database importer's data directory."""

import contextlib
import fcntl
import json
from collections.abc import Iterator
from pathlib import Path

from teatree.paths import data_dir_root
from teatree.utils.durable_file import write_durably


def ledger_path() -> Path:
    return data_dir_root() / "bad_artifacts.json"


def _read(ledger: Path) -> list[str]:
    try:
        data = json.loads(ledger.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return []
    return [entry for entry in data if isinstance(entry, str)] if isinstance(data, list) else []


def _write(ledger: Path, paths: list[str]) -> None:
    write_durably(ledger, json.dumps(sorted(set(paths)), indent=2) + "\n")


@contextlib.contextmanager
def _exclusive() -> Iterator[Path]:
    """Use one resolved path from lock acquisition through publication."""
    ledger = ledger_path()
    ledger.parent.mkdir(parents=True, exist_ok=True)
    with ledger.with_suffix(".lock").open("a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield ledger


def is_bad(path: str) -> bool:
    return path in list_bad()


def mark_bad(path: str) -> None:
    with _exclusive() as ledger:
        paths = _read(ledger)
        if path not in paths:
            _write(ledger, [*paths, path])


def unmark(path: str) -> bool:
    with _exclusive() as ledger:
        paths = _read(ledger)
        if path not in paths:
            return False
        _write(ledger, [entry for entry in paths if entry != path])
        return True


def list_bad() -> list[str]:
    return _read(ledger_path())


def clear_all() -> None:
    with _exclusive() as ledger:
        ledger.unlink(missing_ok=True)
