"""The process tables the pods that share the checkout volume publish about themselves.

A pod sees only its own PID namespace, so a reaper in one pod cannot see the agents that work in a checkout from
another. Each peer pod runs :mod:`~teatree.core.cleanup.venue_table_publisher`, which answers a request generation the
reader bumps with a table file on the volume. A table counts only when it answers the reader's own generation, so a
peer that is silent, stopped or behind is named and refuses the read, never read as an empty pod.
"""

import fcntl
import json
import os
import socket
import time
from collections.abc import Collection
from dataclasses import asdict, dataclass
from pathlib import Path

from teatree.config import clone_root
from teatree.types import RawAPIDict

DIRECTORY_NAME = ".teatree-pod-tables"
ANSWER_SECONDS = 5.0
POLL_SECONDS = 0.1
ABANDONED_AFTER_SECONDS = 3600.0
_REQUEST = "request"
_LOCK = ".request.lock"
_TABLE_SUFFIX = ".json"


@dataclass(frozen=True, slots=True)
class PodTable:
    pod: str
    generation: int
    usable: bool
    paths: tuple[str, ...] = ()
    gaps: tuple[str, ...] = ()
    eviction_gaps: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class PeerReading:
    tables: tuple[PodTable, ...] = ()
    refusals: tuple[str, ...] = ()


def own_pod_name() -> str:
    return socket.gethostname()


def tables_directory() -> Path:
    return clone_root() / DIRECTORY_NAME


def request_generation() -> int:
    """Ask every peer for a fresh table: a number above every one asked or answered before it."""
    directory = tables_directory()
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / _LOCK).open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        generation = max(requested_generation() + 1, time.time_ns())
        _write_atomically(directory / _REQUEST, str(generation))
    return generation


def requested_generation() -> int:
    try:
        return int((tables_directory() / _REQUEST).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0


def publish(table: PodTable) -> None:
    tables_directory().mkdir(parents=True, exist_ok=True)
    _write_atomically(_table_path(table.pod), json.dumps(asdict(table)))


def read_fresh(pods: Collection[str], *, wait_seconds: float | None = None) -> PeerReading:
    """Every pod's table answering a request made now, or the refusal naming each pod that did not."""
    if not pods:
        _discard_abandoned(pods)
        return PeerReading()
    try:
        generation = request_generation()
    except OSError as exc:
        return PeerReading(
            refusals=(f"no request for peer tables could be written under {tables_directory()} ({exc})",)
        )
    deadline = time.monotonic() + (ANSWER_SECONDS if wait_seconds is None else wait_seconds)
    while True:
        read = {pod: _read_table(pod) for pod in sorted(pods)}
        behind = [pod for pod, table in read.items() if _behind(table, generation)]
        if not behind or time.monotonic() >= deadline:
            break
        time.sleep(POLL_SECONDS)
    _discard_abandoned(pods)
    refusals = tuple(_refusal(pod, read[pod], generation) for pod in behind)
    tables = tuple(table for table in read.values() if isinstance(table, PodTable) and table.generation >= generation)
    unusable = tuple(
        f"pod {table.pod} could not read its process table ({'; '.join(table.gaps) or 'no reason given'})"
        for table in tables
        if not table.usable
    )
    return PeerReading(tables, (*refusals, *unusable))


def _behind(table: PodTable | str, generation: int) -> bool:
    return not isinstance(table, PodTable) or table.generation < generation


def _refusal(pod: str, table: PodTable | str, generation: int) -> str:
    if isinstance(table, str):
        return f"pod {pod} {table}"
    return f"pod {pod} answered request {table.generation}, not {generation}: its publisher has stopped or is behind"


def _read_table(pod: str) -> PodTable | str:
    """The pod's table, or the sentence saying why there is none."""
    try:
        document = json.loads(_table_path(pod).read_text(encoding="utf-8"))
        return _decode_table(pod, document)
    except FileNotFoundError:
        return "has published no table: it is booting, or runs no publisher"
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return f"published a table that cannot be read ({type(exc).__name__}: {exc})"


def _decode_table(pod: str, document: RawAPIDict) -> PodTable:
    generation, usable = document["generation"], document["usable"]
    if document["pod"] != pod or type(generation) is not int or not isinstance(usable, bool):
        msg = "invalid pod identity, generation or usability flag"
        raise ValueError(msg)
    return PodTable(
        pod,
        generation,
        usable,
        _string_entries(document["paths"]),
        _string_entries(document["gaps"]),
        _string_entries(document["eviction_gaps"]),
    )


def _string_entries(entries: object) -> tuple[str, ...]:
    if not isinstance(entries, list) or not all(isinstance(entry, str) for entry in entries):
        msg = "expected a list of strings in the pod table"
        raise ValueError(msg)
    return tuple(entries)


def _discard_abandoned(pods: Collection[str]) -> None:
    """Tables of pods the roster no longer names are removed once nothing has rewritten them for an hour."""
    cutoff = time.time() - ABANDONED_AFTER_SECONDS
    try:
        entries = list(tables_directory().glob(f"*{_TABLE_SUFFIX}"))
    except OSError:
        return
    for entry in entries:
        if entry.stem not in pods:
            try:
                if entry.stat().st_mtime < cutoff:
                    entry.unlink()
            except OSError:
                continue


def _table_path(pod: str) -> Path:
    return tables_directory() / f"{pod}{_TABLE_SUFFIX}"


def _write_atomically(path: Path, text: str) -> None:
    draft = path.with_name(f".{path.name}.{os.getpid()}")
    draft.write_text(text, encoding="utf-8")
    draft.replace(path)


__all__ = [
    "PeerReading",
    "PodTable",
    "own_pod_name",
    "publish",
    "read_fresh",
    "request_generation",
    "requested_generation",
    "tables_directory",
]
