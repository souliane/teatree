import logging
import threading
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from teatree.core import backend_factory
from teatree.core.backend_protocols import BackendResolutionError
from teatree.core.forge_pr_probe import PrProbe, forge_for_repo, record_open_pr_read
from teatree.utils.run import CommandFailedError

logger = logging.getLogger(__name__)


@dataclass
class RepoSnapshot:
    lock: threading.Lock = field(default_factory=threading.Lock)
    loaded: bool = False
    complete: bool = False
    branches: dict[str, str] = field(default_factory=dict)

    def load(self, repo: str) -> None:
        self.loaded = True
        try:
            self.complete = self._read_list(repo)
        except (httpx.HTTPError, BackendResolutionError, CommandFailedError, KeyError, ValueError, TypeError, OSError):
            self.complete = False
        record_open_pr_read(repo, complete=self.complete)
        if not self.complete:
            logger.warning(
                "GitLab branch index could not read a complete open-MR list for %s — absent branches are UNKNOWN", repo
            )

    def _read_list(self, repo: str) -> bool:
        host = backend_factory.code_host_for_repo_from_overlay(repo)
        if host is None or "error" in host.get_repo(repo=repo):
            return False
        rows = host.list_prs(repo=repo, state="open")
        complete = isinstance(rows, list)
        for row in rows:
            if not isinstance(row, dict):
                complete = False
                continue
            branch, url = row.get("source_branch"), row.get("web_url")
            if isinstance(branch, str) and branch.strip() and isinstance(url, str) and url.strip():
                self.branches[branch] = url
            else:
                complete = False
        return complete


class BranchProbeIndex:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._repos: dict[str, RepoSnapshot] = {}

    def _snapshot(self, repo: str) -> RepoSnapshot:
        with self._lock:
            return self._repos.setdefault(repo, RepoSnapshot())

    def warned_open_pr_failure(self, repo_dir: str | Path, branch: str) -> bool:
        if not branch:
            return False
        repo = str(Path(repo_dir).resolve())
        with self._lock:
            snapshot = self._repos.get(repo)
        if snapshot is None or forge_for_repo(repo) != "gitlab":
            return False
        with snapshot.lock:
            return snapshot.loaded and not snapshot.complete

    def open_pr(self, repo_dir: str | Path, branch: str) -> PrProbe | None:
        repo = str(Path(repo_dir).resolve())
        if forge_for_repo(repo) != "gitlab":
            return None
        if not branch:
            return PrProbe.unknown()
        snapshot = self._snapshot(repo)
        with snapshot.lock:
            if not snapshot.loaded:
                snapshot.load(repo)
            if url := snapshot.branches.get(branch):
                return PrProbe.found(url)
            return PrProbe.none() if snapshot.complete else PrProbe.unknown()


_current: ContextVar[BranchProbeIndex | None] = ContextVar("forge_branch_index", default=None)


def current() -> BranchProbeIndex | None:
    return _current.get()


@contextmanager
def scope() -> Generator[BranchProbeIndex]:
    if (existing := current()) is not None:
        yield existing
        return
    index = BranchProbeIndex()
    token = _current.set(index)
    try:
        yield index
    finally:
        _current.reset(token)
