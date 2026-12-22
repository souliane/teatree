"""A slot's runner: it serves one signed run of an allowlisted target, then exits so the container restarts clean.

A stop request ends the wait for a run, never a run in flight: that run ends when its worker hangs up, which is how a
worker parks it at a deploy, and the pod's own termination grace bounds the wait.

The runner owns its socket directory as root; the run is started as another user, so it cannot write it (identity.py).
"""

import dataclasses
import os
import secrets
import shutil
import signal
import socket
import sys
import tempfile
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from teatree.agent_sandbox import child, protocol, run_directories, trust
from teatree.agent_sandbox.cgroup_memory import RECORD_NAME, MemoryRecorder
from teatree.agent_sandbox.env_scope import RUN_CONTEXT_SETTING
from teatree.agent_sandbox.identity import ChildIdentity, SeparationError
from teatree.agent_sandbox.run_temp_cleanup import remove_run_temp
from teatree.agent_sandbox.slot_jobs import JOB_MODULE, JOB_TARGET, SlotJobs
from teatree.agents.coordinator_shell import without_shell_reading_names
from teatree.deploy_roles import AGENT_PROGRAMS
from teatree.ticket_database.suite_server import suite_server_env
from teatree.utils.git_containment.keying import CWD_ROOT_SETTING, DEFAULT_CWD_ROOT
from teatree.utils.staged_socket import bind_staged

SOCKET_NAME = "runner.sock"
#: On the container's own tmpfs, so it names this boot only; the deploy's slot probe reads it once the socket is gone.
LISTENED_MARKER_NAME = "factory-agent-runner.listened"
RUNNER_DIR_SETTING = "FACTORY_AGENT_RUNNER_DIR"
RUN_NAME_SETTING = "FACTORY_AGENT_RUN_NAME"
CHILD_USER_SETTING = "FACTORY_AGENT_CHILD_USER"
DEFAULT_CHILD_USER = "factory"
DEFAULT_RUNNER_DIR = "/run/factory-agent-runner"
LINGER_SECONDS = 10.0
HANDSHAKE_SECONDS = 5.0
STDIO_FDS = 3
EX_CONFIG = 78
NONCE_BYTES = 32
SOCKET_MODE = 0o666
#: The TMPDIR and PYTEST_DEBUG_TEMPROOT the slot's Claude settings give a run, and the runner's own temp root.
RUN_TEMP_ROOTS = (Path("/", "var", "tmp"), Path(tempfile.gettempdir()))

stop_requested = threading.Event()


@dataclass(frozen=True, slots=True)
class RunnerConfig:
    slot_dir: Path
    public_key: Path
    targets: Mapping[str, tuple[str, ...]]
    cwd_root: Path
    child_identity: ChildIdentity | None
    linger_seconds: float = LINGER_SECONDS
    handshake_seconds: float = HANDSHAKE_SECONDS
    kill_grace_seconds: float = child.KILL_GRACE_SECONDS
    listened_marker: Path | None = None
    run_name: str = ""
    run_temp_roots: tuple[Path, ...] = ()


@dataclass(frozen=True, slots=True)
class Run:
    argv: tuple[str, ...]
    env: dict[str, str]
    cwd: Path
    target: str = ""


class RunRefusedError(Exception):
    pass


def default_targets() -> dict[str, tuple[str, ...]]:
    targets = {
        "shell": ("/bin/bash",),
        "self-check": (sys.executable, "-m", "teatree.agent_sandbox.self_check"),
        JOB_TARGET: (sys.executable, "-P", "-m", JOB_MODULE),
    }
    targets.update({name: (path,) for name in AGENT_PROGRAMS if (path := shutil.which(name))})
    return targets


def _admit(request: protocol.Frame, received_fds: int, config: RunnerConfig) -> Run:
    if received_fds != STDIO_FDS:
        msg = "a run needs exactly stdin, stdout and stderr"
        raise RunRefusedError(msg)
    target, argv, env, cwd = (request.get(key) for key in ("target", "argv", "env", "cwd"))
    if not isinstance(target, str) or target not in config.targets:
        msg = f"target {target!r} is not one this slot runs"
        raise RunRefusedError(msg)
    if not (
        isinstance(argv, list)
        and all(isinstance(item, str) for item in argv)
        and isinstance(env, dict)
        and all(isinstance(key, str) and isinstance(value, str) for key, value in env.items())
        and isinstance(cwd, str)
    ):
        msg = "the request is malformed"
        raise RunRefusedError(msg)
    resolved = Path(cwd).resolve()
    if not (resolved.is_dir() and resolved.is_relative_to(config.cwd_root.resolve())):
        msg = f"working directory {cwd} is not under {config.cwd_root}"
        raise RunRefusedError(msg)
    return Run(argv=(*config.targets[target], *argv), env=env, cwd=resolved, target=target)


def _signed_request(frame: protocol.Frame, nonce: bytes, config: RunnerConfig) -> protocol.Frame:
    request, signature = frame.get("request"), frame.get("signature")
    if not (isinstance(request, dict) and isinstance(signature, str)):
        msg = "the connection is unsigned"
        raise RunRefusedError(msg)
    if not trust.verify(config.public_key, nonce + protocol.canonical(request), bytes.fromhex(signature)):
        msg = "the signature is not the worker's"
        raise RunRefusedError(msg)
    return request


def _handshake(conn: socket.socket, config: RunnerConfig) -> tuple[Run, list[int]] | None:
    nonce = secrets.token_bytes(NONCE_BYTES)
    conn.settimeout(config.handshake_seconds)
    fds: list[int] = []
    try:
        named = {"run": config.run_name} if config.run_name else {}
        protocol.send_frame(conn, {"hello": protocol.HELLO, "nonce": nonce.hex(), **named})
        frame, fds = protocol.recv_frame(conn, max_fds=STDIO_FDS)
        run = _admit(_signed_request(frame, nonce, config), len(fds), config)
    except (protocol.FrameError, RunRefusedError, ValueError) as exc:
        protocol.close_all(fds)
        protocol.refuse(conn, str(exc))
        return None
    conn.settimeout(None)
    return run, fds


def _await_run(listener: socket.socket, config: RunnerConfig) -> tuple[socket.socket, Run, list[int]] | None:
    listener.settimeout(child.POLL_SECONDS)
    while not stop_requested.is_set():
        try:
            conn, _address = listener.accept()
        except TimeoutError:
            continue
        admitted = _handshake(conn, config)
        if admitted is not None:
            return conn, *admitted
        conn.close()
    return None


def _serve(
    conn: socket.socket, run: Run, fds: list[int], config: RunnerConfig, base_env: Mapping[str, str]
) -> int | str:
    given = SlotJobs.result_folder(config.slot_dir, config.child_identity) if run.target == JOB_TARGET else {}
    suite_server = suite_server_env(run.env.get(RUN_CONTEXT_SETTING, ""), base_env)
    spec = child.ChildSpec(
        argv=run.argv,
        env=without_shell_reading_names({**base_env, **suite_server, **run.env, **given}),
        cwd=run.cwd,
        identity=config.child_identity,
        on_frame=child.ignore_frame,
    )
    with MemoryRecorder(config.slot_dir / RECORD_NAME):
        return child.run_child(conn, spec, fds, grace_seconds=config.kill_grace_seconds)


def serve_one_run(config: RunnerConfig, base_env: Mapping[str, str]) -> int:
    if config.child_identity is not None:
        config.child_identity.require_cannot_write(config.slot_dir)
    path = config.slot_dir / SOCKET_NAME
    listener = bind_staged(path, backlog=1, mode=SOCKET_MODE)
    if config.listened_marker is not None:
        config.listened_marker.touch()
    try:
        admitted = _await_run(listener, config)
    finally:
        listener.close()
        path.unlink(missing_ok=True)
    status = _serve_admitted(admitted, config, base_env)
    stop_requested.wait(config.linger_seconds)
    return status


def _separate_run_user(config: RunnerConfig) -> ChildIdentity | None:
    """The run's user when it is not the runner's own: only then is what that user left the run's alone."""
    identity = config.child_identity
    return identity if identity is not None and identity.uid != os.geteuid() else None


def _hand_back(config: RunnerConfig) -> str:
    identity = _separate_run_user(config)
    if identity is not None and (left := run_directories.hand_back(config.slot_dir, identity.uid, identity.gid)):
        sys.stderr.write(f"{left}\n")
        return left
    return ""


def _serve_admitted(
    admitted: tuple[socket.socket, Run, list[int]] | None, config: RunnerConfig, base_env: Mapping[str, str]
) -> int:
    if admitted is None:
        return os.EX_TEMPFAIL if _hand_back(config) else 0
    conn, run, fds = admitted
    try:
        with conn:
            try:
                outcome = _serve(conn, run, fds, config, base_env)
            finally:
                # The worker may delete the Job as soon as it receives the outcome.
                lost = _hand_back(config)
            return child.send_outcome(conn, outcome, lost=lost if isinstance(outcome, int) else "")
    finally:
        if (identity := _separate_run_user(config)) is not None:
            try:
                remove_run_temp(config.run_temp_roots, identity)
            except Exception as exc:  # noqa: BLE001 — the run is over; a failed cleanup must not end the runner
                sys.stderr.write(f"the runner could not remove the run's temp files: {exc}\n")


def config_from_env(env: Mapping[str, str]) -> RunnerConfig:
    return RunnerConfig(
        slot_dir=Path(env.get(RUNNER_DIR_SETTING, DEFAULT_RUNNER_DIR)),
        public_key=trust.TrustKeys.from_env(env).public,
        targets=default_targets(),
        cwd_root=Path(env.get(CWD_ROOT_SETTING, DEFAULT_CWD_ROOT)),
        child_identity=ChildIdentity.of_user(env.get(CHILD_USER_SETTING, DEFAULT_CHILD_USER)),
        listened_marker=Path(tempfile.gettempdir()) / LISTENED_MARKER_NAME,
        run_name=env.get(RUN_NAME_SETTING, ""),
    )


def run(config: RunnerConfig) -> int:
    signal.signal(signal.SIGTERM, lambda _signum, _frame: stop_requested.set())
    serve_one_run(config, os.environ)
    return 0


def main(*, run_temp_roots: tuple[Path, ...] = ()) -> int:
    try:
        return run(dataclasses.replace(config_from_env(os.environ), run_temp_roots=run_temp_roots))
    except SeparationError as exc:
        sys.stderr.write(f"the runner will not serve: {exc}\n")
        return EX_CONFIG


if __name__ == "__main__":
    sys.exit(main())
