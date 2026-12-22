"""Resource-safe defaults for direct local pytest calls.

A local ``uv run pytest <paths>`` is serial: the default addopts ask for no xdist
workers, and a local ``-n auto`` resolves to one worker unless the run opts in through
``PYTEST_XDIST_AUTO_NUM_WORKERS``. CI's sharded lanes pass an explicit ``-n`` equal to
their pod's CPU limit. An unsharded whole-tree or oversized-directory call is refused by
pytest_selection before collection. Every run leases its xdist workers from one
host-wide file-lock pool, so concurrent runs share the cores instead of each taking them all.
"""

import errno
import fcntl
import os
import sys
import time
from collections.abc import Collection
from pathlib import Path
from types import TracebackType
from typing import Self

from teatree.utils.env import own_settings_environment
from teatree.utils.hook_registry import loop_registry_dir

TOTAL_TEST_WORKERS_PER_CORE = 1
INHERITED_LEASE_ENV = "FACTORY_PYTEST_WORKER_LEASE"
POOL_ROOT_ENV = "FACTORY_PYTEST_WORKER_POOL_ROOT"
ADDOPTS_ENV = "PYTEST_ADDOPTS"
#: The parent's held slots and worker cap: a nested run that keeps them takes no slot of its own.
POOL_SHARE = frozenset({INHERITED_LEASE_ENV, "PYTEST_XDIST_AUTO_NUM_WORKERS"})
#: The state of the pytest run a process belongs to, which a pytest run it starts does not inherit unless kept.
OUTER_RUN_STATE = frozenset(
    {
        ADDOPTS_ENV,
        "CI_NODE_INDEX",
        "CI_NODE_TOTAL",
        "PYTEST_CURRENT_TEST",
        "PYTEST_XDIST_TESTRUNUID",
        "PYTEST_XDIST_WORKER",
        "PYTEST_XDIST_WORKER_COUNT",
        *POOL_SHARE,
    }
)
COVERAGE_ENV_PREFIXES = ("COV_CORE_", "COVERAGE_")
#: What a run a tool starts inside its caller's session keeps: the caller's slots, worker cap and pytest options.
PARENT_SLOTS_AND_OPTIONS = POOL_SHARE | {ADDOPTS_ENV}

#: The most workers a local run asks for on its own behalf; a dedicated machine or pod opts in explicitly.
LOCAL_MAX_TEST_WORKERS = 2


def bounded_auto_workers(*, explicit: str | None) -> int:
    """Resolve xdist's ``-n auto``: one worker unless the run asked for a number explicitly."""
    try:
        requested = int(explicit or "")
    except ValueError:
        requested = 0
    return max(1, requested)


def local_test_worker_request(workers: int) -> int:
    """Clamp a computed per-agent worker share to the local ceiling."""
    return max(1, min(workers, LOCAL_MAX_TEST_WORKERS))


class PoolUnavailableError(RuntimeError):
    def __init__(self, reason: str, path: Path) -> None:
        super().__init__(f"shared pytest worker pool {reason}: {path}")


class SlotLease:
    def __init__(self, descriptors: list[int]) -> None:
        self._descriptors = descriptors
        self._inherited_marker: str | None = None

    @property
    def workers(self) -> int:
        # An empty lease is a nested run riding the slot its ancestor's blocked worker holds.
        return max(1, len(self._descriptors))

    def release(self) -> None:
        for descriptor in self._descriptors:
            os.close(descriptor)
        self._descriptors.clear()
        if self._inherited_marker and os.environ.get(INHERITED_LEASE_ENV) == self._inherited_marker:
            os.environ.pop(INHERITED_LEASE_ENV, None)

    def mark_inherited(self, marker: str) -> None:
        self._inherited_marker = marker

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, traceback: TracebackType | None
    ) -> None:
        self.release()


class WorkerSlotPool:
    def __init__(self, shared_root: Path, *, capacity: int) -> None:
        self.path = shared_root / "pytest-worker-slots"
        self.capacity = max(1, capacity)

    def session_lease(self, requested: int) -> SlotLease:
        if self._inherits_live_lease():
            return SlotLease([])
        lease = self.acquire(requested)
        marker = f"{self.path}:{os.getpid()}"
        os.environ[INHERITED_LEASE_ENV] = marker
        lease.mark_inherited(marker)
        return lease

    def _inherits_live_lease(self) -> bool:
        marker = os.environ.get(INHERITED_LEASE_ENV, "")
        path, separator, pid = marker.rpartition(":")
        if not separator or path != str(self.path) or not pid.isdecimal():
            return False
        for slot in self.path.glob("slot-*.lock"):
            try:
                descriptor = os.open(slot, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
                try:
                    try:
                        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        if os.read(descriptor, 32).decode().strip() == pid:
                            return True
                finally:
                    os.close(descriptor)
            except OSError:
                continue
        return False

    def acquire(self, requested: int, *, poll_interval: float = 1.0) -> SlotLease:
        try:
            self.path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            reason = "is unavailable"
            raise PoolUnavailableError(reason, self.path) from exc
        reported = False
        while True:
            total = self._shared_capacity()
            target = max(1, min(requested, total))
            descriptors, holder = self._lock_free_slots(target, total)
            if descriptors:
                break
            if not reported:
                sys.stderr.write(
                    f"pytest worker pool at {self.path} has no free slots "
                    f"(capacity {total}); holder pid {holder or 'unknown'}; waiting\n"
                )
                sys.stderr.flush()
                reported = True
            time.sleep(poll_interval)
        if len(descriptors) < requested:
            sys.stderr.write(f"pytest worker pool at {self.path}: granted {len(descriptors)} of {requested}\n")
        return SlotLease(descriptors)

    def _shared_capacity(self) -> int:
        path = self.path / "capacity.lock"
        try:
            root_descriptor = os.open(self.path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW)
            try:
                fcntl.flock(root_descriptor, fcntl.LOCK_EX)
                try:
                    descriptor = os.open(path, os.O_CREAT | os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
                except OSError as exc:
                    if exc.errno not in {errno.EACCES, errno.EPERM, errno.ELOOP}:
                        raise
                    path.unlink(missing_ok=True)
                    descriptor = os.open(path, os.O_CREAT | os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX)
                    try:
                        recorded = int(os.read(descriptor, 32).decode().strip())
                    except (OSError, UnicodeError, ValueError):
                        recorded = None
                    total = max(self.capacity, recorded or 0)
                    if recorded != total:
                        os.lseek(descriptor, 0, os.SEEK_SET)
                        encoded = f"{total}\n".encode()
                        os.write(descriptor, encoded)
                        os.ftruncate(descriptor, len(encoded))
                    self.capacity = total
                    return total
                finally:
                    os.close(descriptor)
            finally:
                os.close(root_descriptor)
        except OSError as exc:
            reason = "is unavailable"
            raise PoolUnavailableError(reason, self.path) from exc

    def _lock_free_slots(self, target: int, total: int) -> tuple[list[int], str]:
        descriptors: list[int] = []
        holder = ""
        slot_path = self.path
        try:
            for slot in range(total):
                slot_path = self.path / f"slot-{slot:04d}.lock"
                descriptor = os.open(slot_path, os.O_CREAT | os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
                try:
                    try:
                        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        if not holder:
                            holder = os.read(descriptor, 32).decode().strip()
                        continue
                    os.ftruncate(descriptor, 0)
                    os.write(descriptor, str(os.getpid()).encode())
                    descriptors.append(descriptor)
                finally:
                    if descriptor not in descriptors:
                        os.close(descriptor)
                if len(descriptors) == target:
                    break
        except OSError as exc:
            SlotLease(descriptors).release()
            reason = "is unreadable"
            raise PoolUnavailableError(reason, slot_path) from exc
        return descriptors, holder


def worker_pool_root() -> Path:
    return Path(os.environ.get(POOL_ROOT_ENV) or loop_registry_dir())


def nested_pytest_env(*, keep: Collection[str] = (), coverage: bool = True, **overrides: str) -> dict[str, str]:
    """The environment of a pytest run this process starts: its own, without the outer run's state it does not *keep*.

    The nested run picks its own settings module. With *coverage* false it also leaves the parent's coverage, for a
    tree the parent does not measure.
    """
    dropped = OUTER_RUN_STATE - set(keep)
    prefixes = () if coverage else COVERAGE_ENV_PREFIXES
    kept = {
        key: value
        for key, value in own_settings_environment().items()
        if key not in dropped and not key.startswith(prefixes)
    }
    return {**kept, **overrides}


__all__ = [
    "ADDOPTS_ENV",
    "COVERAGE_ENV_PREFIXES",
    "INHERITED_LEASE_ENV",
    "LOCAL_MAX_TEST_WORKERS",
    "OUTER_RUN_STATE",
    "PARENT_SLOTS_AND_OPTIONS",
    "POOL_ROOT_ENV",
    "POOL_SHARE",
    "TOTAL_TEST_WORKERS_PER_CORE",
    "PoolUnavailableError",
    "SlotLease",
    "WorkerSlotPool",
    "bounded_auto_workers",
    "local_test_worker_request",
    "nested_pytest_env",
    "worker_pool_root",
]
