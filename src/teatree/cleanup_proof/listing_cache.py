import fcntl
import json
import os
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from teatree.paths import data_dir_root

FAILURE_REUSABLE_FOR_SECONDS = 20.0
LOCK_WAIT_SECONDS = 10.0
LOCK_POLL_SECONDS = 0.05


@dataclass(frozen=True, slots=True)
class ListingCache:
    digest: str

    @classmethod
    def for_url(cls, url: str) -> "ListingCache":
        return cls(sha256(url.encode()).hexdigest())

    @property
    def path(self) -> Path:
        return data_dir_root() / "live-remote" / f"{self.digest}.json"

    @contextmanager
    def locked(self) -> Iterator[None]:
        descriptor = self._acquire()
        try:
            yield
        finally:
            if descriptor is not None:
                os.close(descriptor)

    def _acquire(self) -> int | None:
        try:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.path.parent.chmod(0o700)
            descriptor = os.open(self.path.with_suffix(".lock"), os.O_CREAT | os.O_RDWR, 0o600)
        except OSError:
            return None
        deadline = time.monotonic() + LOCK_WAIT_SECONDS
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    break
                time.sleep(LOCK_POLL_SECONDS)
            except OSError:
                break
            else:
                return descriptor
        os.close(descriptor)
        return None

    def read(self, max_age: float) -> tuple[list[str], str] | None:
        if max_age <= 0:
            return None
        try:
            entry = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(entry, dict):
            return None
        at, lines, failure = entry.get("at"), entry.get("lines"), entry.get("failure")
        if type(at) not in {int, float} or not isinstance(failure, str):
            return None
        if not isinstance(lines, list) or not all(isinstance(line, str) for line in lines):
            return None
        lifetime = min(max_age, FAILURE_REUSABLE_FOR_SECONDS) if failure else max_age
        now = time.time()
        return (lines, failure) if now - lifetime < at <= now else None

    def write(self, lines: list[str], failure: str) -> None:
        temporary: Path | None = None
        try:
            path = self.path
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            path.parent.chmod(0o700)
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
                temporary = Path(stream.name)
                temporary.chmod(0o600)
                json.dump({"at": time.time(), "lines": lines, "failure": failure}, stream)
            temporary.replace(path)
        except OSError:
            pass
        finally:
            if temporary is not None:
                with suppress(OSError):
                    temporary.unlink(missing_ok=True)
