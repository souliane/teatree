"""Bridge refusals matched by token, with directory hints for bounded retries."""

import json
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass
from pathlib import Path

JOURNAL_NAME = "refusals.jsonl"
KEEP_SECONDS = 24 * 3600
PRUNE_BYTES = 256 * 1024

_writing = threading.Lock()


@dataclass(frozen=True, slots=True)
class GrantRefusal:
    at: float
    token_hash: str
    kind: str
    cwd: str
    reason: str


class RefusalJournal:
    def __init__(self, directory: Path, clock: Callable[[], float] = time.time) -> None:
        self._path = directory / JOURNAL_NAME
        self._clock = clock

    def record(self, *, token_hash: str, kind: str, cwd: str, reason: str) -> None:
        line = json.dumps(asdict(GrantRefusal(self._clock(), token_hash, kind, cwd, reason)))
        with _writing:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with self._path.open("a", encoding="utf-8") as journal:
                journal.write(line + "\n")
            if self._path.stat().st_size > PRUNE_BYTES:
                self._prune()

    def for_token(self, token_hash: str, since: float) -> list[GrantRefusal]:
        return [entry for entry in self._entries() if entry.token_hash == token_hash and entry.at >= since]

    def without_token_under(self, paths: Iterable[Path], since: float) -> list[GrantRefusal]:
        roots = [root for path in paths if not _in_main_clone(root := path.resolve())]
        return [
            entry
            for entry in self._entries()
            if not entry.token_hash
            and entry.at >= since
            and any(Path(entry.cwd).is_relative_to(root) for root in roots)
            and not _in_main_clone(Path(entry.cwd))
        ]

    def _entries(self) -> list[GrantRefusal]:
        try:
            lines = self._path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return []
        entries: list[GrantRefusal] = []
        for line in lines:
            try:
                entries.append(GrantRefusal(**json.loads(line)))
            except (ValueError, TypeError):
                continue
        return entries

    def _prune(self) -> None:
        cutoff = self._clock() - KEEP_SECONDS
        kept = [entry for entry in self._entries() if entry.at >= cutoff]
        staging = self._path.with_suffix(".tmp")
        staging.write_text("".join(json.dumps(asdict(entry)) + "\n" for entry in kept), encoding="utf-8")
        staging.replace(self._path)


def _in_main_clone(path: Path) -> bool:
    for directory in (path, *path.parents):
        marker = directory / ".git"
        if marker.exists():
            return marker.is_dir()
    return False
