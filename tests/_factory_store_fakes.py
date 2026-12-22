"""A deployed venue: its Secret Manager files mounted in a directory, with ``gcloud`` and ``pass`` fakes on PATH.

The fakes record every invocation, so a test can prove a mounted name never reached either of them.
"""

import json
import os
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch

from teatree.secret_store import secret_registry
from teatree.secret_store.factory_secrets import GCP_PROJECT_SETTING, MOUNT_DIR_SETTING
from teatree.secret_store.secret_manager import forget_unread
from tests._test_home import home_under

CANARY = "canary-value-7f3e1b9c2d"
GITLAB_SECRET = "factory-gitlab-bot-token"

_FAKE_GCLOUD = """#!/bin/sh
printf '%s\\n' "$*" >> "$FAKE_GCLOUD_LOG"
exit 1
"""

_FAKE_PASS = """#!/bin/sh
printf '%s\\n' "$*" >> "$FAKE_PASS_LOG"
case "$1" in
  show) exit 1 ;;
  insert) cat >/dev/null ;;
esac
exit 0
"""


@dataclass
class FakeVenue:
    root: Path

    @property
    def pass_calls(self) -> list[str]:
        return _lines(self.root / "pass.log")

    @property
    def gcloud_calls(self) -> list[str]:
        return _lines(self.root / "gcloud.log")

    @property
    def home(self) -> Path:
        return self.root / "home"

    @property
    def mount(self) -> Path:
        return self.root / "factory-secrets"

    def mount_file(self, secret_id: str, payload: str) -> None:
        (self.mount / secret_id).write_text(f"{payload}\n", encoding="utf-8")

    def hold(self, name: str, value: str) -> None:
        """Mount *value* where the registry says *name* is read from."""
        container = _container(name)
        if container not in secret_registry.MAP_CONTAINERS:
            self.mount_file(container, value)
            return
        entries = self._map(container)
        entries[name] = value
        (self.mount / container).write_text(json.dumps(entries), encoding="utf-8")

    def drop(self, name: str) -> None:
        container = _container(name)
        if container not in secret_registry.MAP_CONTAINERS:
            (self.mount / container).unlink(missing_ok=True)
            return
        entries = self._map(container)
        entries.pop(name, None)
        (self.mount / container).write_text(json.dumps(entries), encoding="utf-8")

    def empty(self) -> None:
        for path in self.mount.iterdir():
            path.unlink()

    def _map(self, container: str) -> dict[str, str]:
        path = self.mount / container
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def _container(name: str) -> str:
    container = secret_registry.cluster_id(name)
    if container is None:
        msg = f"{name!r} has no Secret Manager container in the registry, so no venue mounts it"
        raise AssertionError(msg)
    return container


def _lines(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8").splitlines() if path.is_file() else []


@contextmanager
def fake_venue(*, mounted: bool = True) -> Iterator[FakeVenue]:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        bin_dir = root / "bin"
        bin_dir.mkdir()
        for name, body in (("gcloud", _FAKE_GCLOUD), ("pass", _FAKE_PASS)):
            (bin_dir / name).write_text(body, encoding="utf-8")
            (bin_dir / name).chmod(0o755)
        venue = FakeVenue(root)
        home_under(root)
        venue.mount.mkdir()
        env = {
            "HOME": str(venue.home),
            "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            "FAKE_PASS_LOG": str(root / "pass.log"),
            "FAKE_GCLOUD_LOG": str(root / "gcloud.log"),
        }
        if mounted:
            env[MOUNT_DIR_SETTING] = str(venue.mount)
        forget_unread()
        with patch.dict(os.environ, env):
            os.environ.pop(GCP_PROJECT_SETTING, None)
            if not mounted:
                os.environ.pop(MOUNT_DIR_SETTING, None)
            try:
                yield venue
            finally:
                forget_unread()
