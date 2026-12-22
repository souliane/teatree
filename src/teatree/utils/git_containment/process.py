"""One git process started by absolute path, its output read whole, under an optional deadline."""

import contextlib
import os
import select
import time
from collections.abc import Callable, Mapping, Sequence
from typing import NamedTuple

NOWHERE = "/dev/null"
READ_SIZE = 65536
SIGKILL = 9
FIRST_EXIT_POLL_SECONDS = 0.001
LONGEST_EXIT_POLL_SECONDS = 0.05
WATCH_MILLISECONDS = 200.0


class Done(NamedTuple):
    returncode: int
    stdout: bytes
    stderr: bytes


class StoppedError(RuntimeError):
    """A watched git was told to stop before it exited; it and every process it started were killed."""


class Watch(NamedTuple):
    """A deadline, and a check asked a few times a second; either ends the git with every process it started."""

    seconds: float
    stop: Callable[[], bool]


def _milliseconds_left(deadline: float | None) -> float | None:
    return None if deadline is None else max(0.0, deadline - time.monotonic()) * 1000


def _drain(chunks: Mapping[int, list[bytes]], deadline: float | None, stop: Callable[[], bool] | None) -> bool:
    poller = select.poll()
    for reader in chunks:
        poller.register(reader, select.POLLIN)
    open_readers = len(chunks)
    while open_readers:
        # A pipe that never stops being readable would keep poll(0) answering after the deadline.
        if deadline is not None and time.monotonic() >= deadline:
            return False
        wait = _milliseconds_left(deadline)
        if stop is not None:
            wait = WATCH_MILLISECONDS if wait is None else min(wait, WATCH_MILLISECONDS)
        events = poller.poll(wait)
        if stop is not None and stop():
            return False
        if not events and stop is None:
            return False
        for reader, _event in events:
            if chunk := os.read(reader, READ_SIZE):
                chunks[reader].append(chunk)
            else:
                poller.unregister(reader)
                open_readers -= 1
    return True


def _exit_status(pid: int, deadline: float | None) -> int | None:
    if deadline is None:
        return os.waitpid(pid, 0)[1]
    pause = FIRST_EXIT_POLL_SECONDS
    while not (reaped := os.waitpid(pid, os.WNOHANG))[0]:
        if time.monotonic() >= deadline:
            return None
        time.sleep(pause)
        pause = min(pause * 2, LONGEST_EXIT_POLL_SECONDS)
    return reaped[1]


class _Child(NamedTuple):
    pid: int
    out_reader: int
    err_reader: int
    grouped: bool

    @classmethod
    def spawn(cls, argv: Sequence[str], env: Mapping[str, str], stdin: bytes | None, *, grouped: bool) -> "_Child":
        out_reader, out_writer = os.pipe()
        err_reader, err_writer = os.pipe()
        in_reader, in_writer = os.pipe() if stdin is not None else (-1, -1)
        stdin_action = (
            (os.POSIX_SPAWN_DUP2, in_reader, 0)
            if stdin is not None
            else (os.POSIX_SPAWN_OPEN, 0, NOWHERE, os.O_RDONLY, 0)
        )
        grouping = {"setpgroup": 0} if grouped else {}
        try:
            pid = os.posix_spawn(
                argv[0],
                list(argv),
                env,
                file_actions=[stdin_action, (os.POSIX_SPAWN_DUP2, out_writer, 1), (os.POSIX_SPAWN_DUP2, err_writer, 2)],
                **grouping,
            )
        except BaseException:
            os.close(out_reader)
            os.close(err_reader)
            raise
        finally:
            os.close(out_writer)
            os.close(err_writer)
            if stdin is not None:
                os.close(in_reader)
        if stdin is not None:
            # A credential request is a few lines, far below the pipe buffer, so the write cannot block.
            os.write(in_writer, stdin)
            os.close(in_writer)
        return cls(pid, out_reader, err_reader, grouped)

    def _kill(self) -> None:
        if not self.grouped:
            os.kill(self.pid, SIGKILL)
            return
        # A group whose processes have all exited but are not reaped yet answers EPERM on a BSD kernel.
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(self.pid, SIGKILL)

    def collect(self, deadline: float | None, stop: Callable[[], bool] | None = None) -> Done:
        chunks: dict[int, list[bytes]] = {self.out_reader: [], self.err_reader: []}
        try:
            drained = _drain(chunks, deadline, stop)
        finally:
            os.close(self.out_reader)
            os.close(self.err_reader)
        status = _exit_status(self.pid, deadline) if drained else None
        if status is None:
            self._kill()
            os.waitpid(self.pid, 0)
            if stop is not None and stop():
                raise StoppedError
            raise TimeoutError
        return Done(
            os.waitstatus_to_exitcode(status), b"".join(chunks[self.out_reader]), b"".join(chunks[self.err_reader])
        )


def run_git(
    real: str,
    options: Sequence[str],
    *command: str,
    env: Mapping[str, str],
    timeout: float | None = None,
    stdin: bytes | None = None,
) -> Done:
    deadline = None if timeout is None else time.monotonic() + timeout
    return _Child.spawn([real, *options, *command], env, stdin, grouped=False).collect(deadline)


def run_watched(real: str, options: Sequence[str], *command: str, env: Mapping[str, str], watch: Watch) -> Done:
    """Like :func:`run_git`, in its own process group, which is killed whole when *watch* ends it."""
    deadline = time.monotonic() + watch.seconds
    return _Child.spawn([real, *options, *command], env, None, grouped=True).collect(deadline, watch.stop)


def read_git(real: str, options: Sequence[str], *command: str, env: Mapping[str, str]) -> bytes:
    return run_git(real, options, *command, env=env).stdout
