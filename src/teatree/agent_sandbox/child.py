"""Run one child on behalf of a connected peer: its streams are the peer's, and it dies when the peer goes away."""

import contextlib
import os
import selectors
import signal
import socket
import subprocess  # noqa: S404 — starting the one child an authenticated peer asked for is this module's whole job
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from teatree.agent_sandbox import protocol
from teatree.agent_sandbox.identity import ChildIdentity
from teatree.utils.exit_status import exit_status

POLL_SECONDS = 0.1
KILL_GRACE_SECONDS = 3.0
SPAWN_FAILED_STATUS = 127
#: A frame the peer began is read to its end within this, or the peer is as good as gone.
FRAME_SECONDS = 5.0


def ignore_frame(frame: protocol.Frame) -> None:
    del frame


@dataclass(frozen=True, slots=True)
class ChildSpec:
    argv: tuple[str, ...]
    env: Mapping[str, str]
    cwd: Path
    identity: ChildIdentity | None = None
    on_frame: Callable[[protocol.Frame], None] = ignore_frame


def kill_group(child: subprocess.Popen[bytes], grace_seconds: float) -> int:
    with contextlib.suppress(ProcessLookupError):
        os.killpg(child.pid, signal.SIGTERM)
    try:
        return child.wait(timeout=grace_seconds)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(child.pid, signal.SIGKILL)
        return child.wait()


def _took_a_frame(conn: socket.socket, on_frame: Callable[[protocol.Frame], None]) -> bool:
    conn.settimeout(FRAME_SECONDS)
    try:
        frame, _fds = protocol.recv_frame(conn)
    except protocol.FrameError:
        return False
    on_frame(frame)
    return True


def _watch(
    conn: socket.socket,
    child: subprocess.Popen[bytes],
    grace_seconds: float,
    stop: threading.Event | None,
    on_frame: Callable[[protocol.Frame], None],
) -> int:
    with selectors.DefaultSelector() as selector:
        selector.register(conn, selectors.EVENT_READ)
        while (code := child.poll()) is None:
            if stop is not None and stop.is_set():
                return exit_status(kill_group(child, grace_seconds))
            if selector.select(timeout=POLL_SECONDS) and not _took_a_frame(conn, on_frame):
                return exit_status(kill_group(child, grace_seconds))
    return exit_status(code)


def spawn(spec: ChildSpec, fds: list[int]) -> subprocess.Popen[bytes]:
    stdin, stdout, stderr = fds
    return subprocess.Popen[bytes](
        spec.argv,
        env=dict(spec.env),
        cwd=spec.cwd,
        stdin=stdin,
        stdout=stdout,
        stderr=stderr,
        start_new_session=True,
        text=False,
        **(spec.identity.popen_arguments() if spec.identity else {}),
    )


def run_child(
    conn: socket.socket,
    spec: ChildSpec,
    fds: list[int],
    *,
    grace_seconds: float = KILL_GRACE_SECONDS,
    stop: threading.Event | None = None,
) -> int | str:
    try:
        started = spawn(spec, fds)
    except OSError as exc:
        return f"could not start {spec.argv[0]}: {exc}"
    finally:
        protocol.close_all(fds)
    return _watch(conn, started, grace_seconds, stop, spec.on_frame)


def send_outcome(conn: socket.socket, outcome: int | str, *, lost: str = "") -> int:
    if lost:
        with contextlib.suppress(OSError):
            protocol.send_frame(conn, {"lost": lost})
        return os.EX_TEMPFAIL
    with contextlib.suppress(OSError):
        protocol.send_frame(conn, {"exit": outcome} if isinstance(outcome, int) else {"refused": outcome})
    return outcome if isinstance(outcome, int) else SPAWN_FAILED_STATUS
