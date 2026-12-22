import json
import os
from pathlib import Path


class MemoryStore:
    label = "the memory store"

    def __init__(self) -> None:
        self.entries: dict[str, str] = {}

    def read(self, key: str) -> str | None:
        return self.entries.get(key)

    def write(self, key: str, value: str) -> bool:
        self.entries[key] = value
        return True

    def remove(self, key: str) -> bool:
        return self.entries.pop(key, None) is not None

    def names(self, prefix: str) -> frozenset[str]:
        stem = prefix.rstrip("/")
        root = f"{stem}/" if stem else ""
        return frozenset(
            name[len(root) :] for name in self.entries if name.startswith(root) and "/" not in name[len(root) :]
        )

    def remedy(self, key: str) -> str:
        return f"`memory set {key}`"


FILE_ENV = "FACTORY_TEST_SECRET_FILE"
NAMES_ENV = "FACTORY_TEST_SECRET_DIR"


class JsonFileStore:
    """A store kept in the JSON file ``$FACTORY_TEST_SECRET_FILE`` names, read at every call, for harnesses to seed.

    Each read and write appends ``["show", key]`` or ``["insert", key]`` to ``<file>.log``; a ``<file>.readonly``
    marker makes writes fail. Names are the files directly under ``$FACTORY_TEST_SECRET_DIR/<prefix>``.
    """

    label = "the test secret file"

    @staticmethod
    def _path() -> Path | None:
        raw = os.environ.get(FILE_ENV, "")
        return Path(raw) if raw else None

    def _entries(self) -> dict[str, str]:
        path = self._path()
        return json.loads(path.read_text(encoding="utf-8")) if path is not None and path.exists() else {}

    def _log(self, verb: str, key: str) -> None:
        path = self._path()
        if path is not None:
            with Path(f"{path}.log").open("a", encoding="utf-8") as log:
                log.write(json.dumps([verb, key]) + "\n")

    def read(self, key: str) -> str | None:
        self._log("show", key)
        return self._entries().get(key)

    def write(self, key: str, value: str) -> bool:
        self._log("insert", key)
        path = self._path()
        if path is None or Path(f"{path}.readonly").exists():
            return False
        entries = self._entries()
        entries[key] = value.strip()
        path.write_text(json.dumps(entries), encoding="utf-8")
        return True

    def remove(self, key: str) -> bool:
        path = self._path()
        entries = self._entries()
        if path is None or key not in entries:
            return False
        del entries[key]
        path.write_text(json.dumps(entries), encoding="utf-8")
        return True

    def names(self, prefix: str) -> frozenset[str]:
        root = os.environ.get(NAMES_ENV, "")
        folder = Path(root) / prefix if root else None
        if folder is None or not folder.is_dir():
            return frozenset()
        return frozenset(entry.name for entry in folder.iterdir() if entry.is_file())

    def remedy(self, key: str) -> str:
        return f"`test set {key}`"
