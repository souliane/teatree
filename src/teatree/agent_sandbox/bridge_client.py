"""The slot's side of the bridge: hand the worker the caller's streams for one MCP server, hook or `t3` command."""

import os
import socket
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

from teatree.agent_sandbox import protocol
from teatree.agent_sandbox.bridge import (
    BRIDGE_DIR_SETTING,
    CWD_ROOT_SETTING,
    DEFAULT_BRIDGE_DIR,
    DEFAULT_CWD_ROOT,
    HOOK_ENV_NAMES,
    SOCKET_NAME,
    under_the_workspaces,
)
from teatree.core.invocation_cwd import caller_cwd

RUN_TOKEN_SETTING = "FACTORY_AGENT_RUN_TOKEN"  # noqa: S105 — the variable's NAME, not a token
EX_USAGE = 64
EX_UNAVAILABLE = 69
STDIO = (0, 1, 2)
KINDS = ("mcp", "hook", "t3")


def _exit_status_of(conn: socket.socket) -> int:
    answer, _fds = protocol.recv_frame(conn)
    if "refused" in answer:
        sys.stderr.write(f"the bridge refused: {answer['refused']}\n")
        return EX_USAGE
    return int(str(answer["exit"]))


def request_directory(env: Mapping[str, str]) -> Path:
    """A process a ``t3`` launcher started in the image's project names the workspace its caller stood in."""
    root = Path(env.get(CWD_ROOT_SETTING, DEFAULT_CWD_ROOT))
    process = Path.cwd()
    if under_the_workspaces(process, root):
        return process
    caller = caller_cwd()
    return caller if under_the_workspaces(caller, root) else process


def run_through_bridge(kind: str, argv: Sequence[str], env: Mapping[str, str]) -> int:
    request = {
        "token": env[RUN_TOKEN_SETTING],
        "kind": kind,
        "argv": list(argv),
        "cwd": str(request_directory(env)),
        "env": {name: env[name] for name in HOOK_ENV_NAMES if name in env},
    }
    socket_path = Path(env.get(BRIDGE_DIR_SETTING, DEFAULT_BRIDGE_DIR)) / SOCKET_NAME
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.connect(str(socket_path))
        protocol.send_frame(conn, request, fds=STDIO)
        return _exit_status_of(conn)


def _tell_the_bridge_of_the_missing_grant(kind: str, argv: Sequence[str]) -> None:
    try:
        run_through_bridge(kind, argv, {**os.environ, RUN_TOKEN_SETTING: ""})
    except (OSError, protocol.FrameError):
        return


def call(kind: str, argv: Sequence[str]) -> int:
    if not os.environ.get(RUN_TOKEN_SETTING):
        _tell_the_bridge_of_the_missing_grant(kind, argv)
        sys.stderr.write(f"no {RUN_TOKEN_SETTING} in the environment: this run was given no bridge grant\n")
        return EX_USAGE
    try:
        return run_through_bridge(kind, argv, os.environ)
    except (OSError, protocol.FrameError) as exc:
        sys.stderr.write(f"the worker's bridge is not reachable: {exc}\n")
        return EX_UNAVAILABLE


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] not in KINDS:
        sys.stderr.write(f"usage: bridge_client {'|'.join(KINDS)} [argument ...]\n")
        return EX_USAGE
    return call(args[0], args[1:])


if __name__ == "__main__":
    sys.exit(main())
