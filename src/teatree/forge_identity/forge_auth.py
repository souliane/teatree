"""The factory's GitLab login for the tools that read no secret store: git's credential file and glab's config."""

import fcntl
import os
import tempfile
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import yaml

from teatree.forge_identity.confirmed_read import confirmed_read
from teatree.seam_default.credentials import stored_gitlab_token
from teatree.utils.forge import GIT_TOKEN_USERNAMES
from teatree.utils.run import run_allowed_to_fail, run_checked

GITLAB_HOST = "gitlab.com"
_SCOPED_HELPER = f"credential.https://{GITLAB_HOST}.helper"


class ForgeAuthError(RuntimeError):
    @classmethod
    def not_written(cls, path: Path) -> "ForgeAuthError":
        return cls(f"{path} did not read back as written, so git and glab cannot be trusted to log in")


@dataclass(frozen=True, slots=True)
class ForgeLogin:
    home: Path

    @property
    def git_credentials(self) -> Path:
        return self.home / ".git-credentials"

    @property
    def glab_config(self) -> Path:
        return self.home / ".config" / "glab-cli" / "config.yml"

    def materialise(self) -> bool:
        """Write both logins from the stored PAT; with none stored, remove them so no stale token lingers."""
        with exclusive_login(self.home):
            token = confirmed_read(stored_gitlab_token)
            if not token:
                self.git_credentials.unlink(missing_ok=True)
                self._write_glab(None)
                return False
            run_checked(["git", "config", "--global", "credential.helper", "store"])
            _keep_store_helper_for_gitlab()
            replace_privately(self.git_credentials, f"https://{GIT_TOKEN_USERNAMES['gitlab']}:{token}@{GITLAB_HOST}\n")
            self._write_glab(token)
            return True

    def _write_glab(self, token: str | None) -> None:
        config = _loaded(self.glab_config)
        hosts = config.setdefault("hosts", {})
        if token is None:
            if hosts.pop(GITLAB_HOST, None) is None:
                return
        else:
            hosts[GITLAB_HOST] = {**hosts.get(GITLAB_HOST, {}), "token": token, "api_protocol": "https"}
        replace_privately(self.glab_config, yaml.safe_dump(config, sort_keys=False))


class _LoginLock:
    """One writer at a time per home across processes; the holder re-enters without waiting on itself."""

    def __init__(self) -> None:
        self._threads = threading.RLock()
        self._held = False

    @contextmanager
    def held(self, home: Path) -> Iterator[None]:
        with self._threads:
            if self._held:
                yield
                return
            lock = home / ".config" / "teatree" / "login.lock"
            lock.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with lock.open("a", encoding="utf-8") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX)
                self._held = True
                try:
                    yield
                finally:
                    self._held = False


exclusive_login = _LoginLock().held


def _keep_store_helper_for_gitlab() -> None:
    """A gitlab.com helper list that resets the global one hides the stored login; ``store`` goes last."""
    listed = run_allowed_to_fail(["git", "config", "--global", "--get-all", _SCOPED_HELPER], expected_codes=None)
    helpers = listed.stdout.splitlines()
    after_last_reset = helpers[max((i for i, helper in enumerate(helpers) if helper == ""), default=-1) + 1 :]
    if listed.stdout and "store" not in after_last_reset:
        run_checked(["git", "config", "--global", "--add", _SCOPED_HELPER, "store"])


def _loaded(path: Path) -> dict:
    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    return loaded if isinstance(loaded, dict) else {}


def replace_privately(path: Path, text: str) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, staged = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    Path(staged).replace(path)
    if path.read_text(encoding="utf-8") != text:
        raise ForgeAuthError.not_written(path)
