"""The worker's side of what a slot needs from the worker: MCP, hook scripts and database commands, on a run token.

A hook or a ``t3`` command runs in a child of its own; every MCP request is served by the worker's one MCP server.
"""

import logging
import os
import re
import select
import shutil
import socket
import sys
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from teatree.agent_sandbox import child, on_behalf_argv, protocol
from teatree.agent_sandbox.grants import Grant, GrantBook, token_hash
from teatree.agent_sandbox.hook_input import HookRoots, screen_hook_input
from teatree.agent_sandbox.refusals import RefusalJournal
from teatree.agent_sandbox.run_reach import is_inside, own_checkouts, reach_refusal
from teatree.agent_sandbox.runner import CWD_ROOT_SETTING, DEFAULT_CWD_ROOT
from teatree.agent_sandbox.t3_routes import (
    ADMIN_ASKER,
    REVIEW_RUN_WRITES_NOTHING,
    SEPARATOR,
    Bound,
    Route,
    Via,
    arguments_after,
    classify,
    command_words,
)
from teatree.agents.agent_t3_forms import ProviderReachingFormError, agent_form
from teatree.agents.live_delivery import TICKET_ID_ENV
from teatree.core.forge_url import umbrella_row
from teatree.core.gates.run_step_gate import Step, run_step_refusal
from teatree.core.mcp_registration import COLLEAGUE_ARG
from teatree.deploy_layout import IMAGE_HOME, IMAGE_SRC_DIR
from teatree.git_sha import is_full_git_sha
from teatree.mcp.run_scope import BridgedRun, RunOwn
from teatree.owner_asks.owner_ask_pointer import FILING_ROW_KIND
from teatree.paths import SourceTree
from teatree.utils.agent_spawn_marker import dispatched_agent_env
from teatree.utils.env import RUN_TASK_ENV
from teatree.utils.staged_socket import bind_staged

logger = logging.getLogger(__name__)

SOCKET_NAME = "bridge.sock"
GRANTS_DIR_NAME = "grants"
NO_CHECKOUT_DIR_NAME = "no-checkout"
BRIDGE_DIR_SETTING = "FACTORY_AGENT_BRIDGE_DIR"
DEFAULT_BRIDGE_DIR = "/run/factory-agent-bridge"
HOOK_DIRECTORIES = (("hooks", "scripts"), ("scripts", "hooks"))
HOOK_ENV_NAMES = ("CLAUDE_PROJECT_DIR",)
STDIO_FDS = 3
BACKLOG = 16
HANDSHAKE_SECONDS = 5.0
HOOK_INPUT_LIMIT = 1024 * 1024
HOOK_INPUT_SECONDS = 5.0
HOOK_NAME = re.compile(r"[A-Za-z0-9_]+\.py")
HOOK_ARGUMENT = re.compile(r"[A-Za-z0-9_.:=-]+")

#: Serves one admitted run's descriptors from the worker's MCP server until its session ends; returns its exit status.
type McpService = Callable[[BridgedRun, socket.socket, list[int], threading.Event], int]
type _ServedSession = Callable[[socket.socket, list[int], threading.Event], int]


TRANSPORT_OPTION = "--transport"
#: The one flag of a served command the worker's command takes too: a slot's request to replace its pushed branch.
SERVED_FLAGS = frozenset({"--force-with-lease"})
#: What a served command may name and the worker leaves out: the run's own ticket decides each of these.
_LEFT_OUT = frozenset({"--branch", "--remote", "--repo", "--json"})
HELP_FLAG = "--help"


def _is_transport_option(argument: str) -> bool:
    name = argument.split("=", 1)[0]
    return len(name) > len("--") and TRANSPORT_OPTION.startswith(name)


def image_source_tree(env: Mapping[str, str]) -> Path:
    """The factory's source tree here: the one its setting names, else the image's."""
    return SourceTree.configured(env) or Path(IMAGE_SRC_DIR)


def under_the_workspaces(path: Path, root: Path) -> bool:
    return path.resolve().is_relative_to(root.resolve())


class RefusedError(Exception):
    pass


class GrantRefusedError(RefusedError):
    pass


def _transcript_roots(env: Mapping[str, str]) -> tuple[Path, ...]:
    claude_home = Path(env.get("CLAUDE_CONFIG_DIR", Path(env.get("HOME", IMAGE_HOME)) / ".claude"))
    return (claude_home / "projects",)


def _read_to_the_end(descriptor: int) -> bytes:
    chunks: list[bytes] = []
    size = 0
    deadline = time.monotonic() + HOOK_INPUT_SECONDS
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([descriptor], [], [], remaining)[0]:
            msg = "the hook's input did not arrive"
            raise RefusedError(msg)
        chunk = os.read(descriptor, 65536)
        if not chunk:
            return b"".join(chunks)
        size += len(chunk)
        if size > HOOK_INPUT_LIMIT:
            msg = f"the hook's input is too large (over {HOOK_INPUT_LIMIT} bytes)"
            raise RefusedError(msg)
        chunks.append(chunk)


@dataclass(frozen=True, slots=True)
class BridgeConfig:
    directory: Path
    src_dir: Path
    t3_command: tuple[str, ...]
    python: str
    env: Mapping[str, str]
    cwd_root: Path
    transcript_roots: tuple[Path, ...] = ()
    mailbox_env: Callable[[int], Mapping[str, str]] = lambda _task_id: {}
    serve_mcp: McpService | None = None

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> "BridgeConfig":
        directory = Path(env.get(BRIDGE_DIR_SETTING, DEFAULT_BRIDGE_DIR))
        if generation := env.get("FACTORY_GENERATION", "").strip():
            if not is_full_git_sha(generation):
                msg = "FACTORY_GENERATION must name a full commit sha for the worker bridge"
                raise ValueError(msg)
            directory = directory / "g" / generation
        return cls(
            directory=directory,
            src_dir=image_source_tree(env),
            t3_command=(shutil.which("t3") or "t3",),
            python=sys.executable,
            env=dict(env),
            cwd_root=Path(env.get(CWD_ROOT_SETTING, DEFAULT_CWD_ROOT)),
            transcript_roots=_transcript_roots(env),
        )

    @property
    def hook_roots(self) -> HookRoots:
        return HookRoots(workspaces=self.cwd_root, transcripts=self.transcript_roots)

    @property
    def socket_path(self) -> Path:
        return self.directory / SOCKET_NAME

    @property
    def grants(self) -> GrantBook:
        return GrantBook(self.directory / GRANTS_DIR_NAME)


class BridgeServer:
    """Serving starts when it is built and ends at `stop`."""

    def __init__(self, config: BridgeConfig, grants: GrantBook) -> None:
        self._config = config
        self._grants = grants
        self._journal = RefusalJournal(config.directory)
        self._stop = threading.Event()
        config.directory.mkdir(parents=True, exist_ok=True)
        self._listener = bind_staged(config.socket_path, backlog=BACKLOG)
        bound = config.socket_path.lstat()
        self._socket_identity = (bound.st_dev, bound.st_ino)
        self._listener.settimeout(child.POLL_SECONDS)
        self._thread = threading.Thread(target=self._accept_loop, name="factory-agent-bridge", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join()
        self._listener.close()
        try:
            remaining = self._config.socket_path.lstat()
        except FileNotFoundError:
            return
        if (remaining.st_dev, remaining.st_ino) == self._socket_identity:
            self._config.socket_path.unlink(missing_ok=True)

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _address = self._listener.accept()
            except TimeoutError:
                continue
            threading.Thread(target=self._serve, args=(conn,), name="factory-agent-bridge-run", daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        with conn:
            conn.settimeout(HANDSHAKE_SECONDS)
            try:
                frame, fds = protocol.recv_frame(conn, max_fds=STDIO_FDS)
            except protocol.FrameError:
                return
            try:
                admitted = self._admit(frame, len(fds))
                if frame.get("kind") == "hook":
                    self._screen_hook_input(fds)
                elif frame.get("kind") == "t3":
                    self._without_a_terminal(fds)
            except RefusedError as exc:
                self._note_refusal(frame, exc)
                protocol.close_all(fds)
                protocol.refuse(conn, str(exc))
                return
            conn.settimeout(None)
            if isinstance(admitted, child.ChildSpec):
                outcome = child.run_child(conn, admitted, fds, stop=self._stop)
            else:
                outcome = admitted(conn, fds, self._stop)
            child.send_outcome(conn, outcome)

    def _note_refusal(self, frame: protocol.Frame, exc: RefusedError) -> None:
        token = frame.get("token")
        digest = token_hash(token) if isinstance(token, str) and token else ""
        kind, cwd = str(frame.get("kind", "")), str(frame.get("cwd", ""))
        logger.warning("the bridge refused a %r request from %r (token %s): %s", kind, cwd, digest[:12] or "none", exc)
        if isinstance(exc, GrantRefusedError):
            self._journal.record(token_hash=digest, kind=kind, cwd=cwd, reason=str(exc))

    def _admit(self, frame: protocol.Frame, received_fds: int) -> "child.ChildSpec | _ServedSession":
        token, kind, argv, cwd = (frame.get(key) for key in ("token", "kind", "argv", "cwd"))
        grant = self._grants.lookup(token) if isinstance(token, str) else None
        if grant is None:
            msg = "the run token is unknown, revoked or expired"
            raise GrantRefusedError(msg)
        if not (received_fds == STDIO_FDS and isinstance(argv, list) and all(isinstance(a, str) for a in argv)):
            msg = "the request is malformed"
            raise RefusedError(msg)
        env = {**self._config.env, **dict(grant.env)}
        working = self._working_directory(cwd)
        match kind:
            case "mcp":
                if (serve := self._config.serve_mcp) is None:
                    msg = "this bridge serves no MCP server"
                    raise RefusedError(msg)
                run = BridgedRun(
                    task_id=grant.task_id,
                    serve_flags=grant.mcp_flags,
                    environment=env,
                    mailbox=self._config.mailbox_env(grant.task_id),
                    checkout=working,
                    still_granted=lambda: self._grants.lookup(str(token)) is not None,
                )
                return partial(serve, run)
            case "hook":
                return self._hook(argv, frame.get("env"), env, working)
            case "t3":
                return self._t3(argv, {**env, **self._run_marks(grant)}, working, grant)
        msg = f"{kind!r} is not something the bridge serves"
        raise RefusedError(msg)

    @staticmethod
    def _run_marks(grant: Grant) -> dict[str, str]:
        """What tells a command the worker runs for a slot that a run asked for it, not a person."""
        ticket = {} if grant.ticket_pk is None else {TICKET_ID_ENV: str(grant.ticket_pk)}
        return {RUN_TASK_ENV: str(grant.task_id), **dispatched_agent_env(), **ticket}

    @staticmethod
    def _without_a_terminal(fds: list[int]) -> None:
        """A terminal the slot opened is not a person at the worker: the command reads nothing from it."""
        if os.isatty(fds[0]):
            os.close(fds[0])
            fds[0] = os.open(os.devnull, os.O_RDONLY)

    def _screen_hook_input(self, fds: list[int]) -> None:
        screened = screen_hook_input(_read_to_the_end(fds[0]), self._config.hook_roots)
        replacement = os.memfd_create("hook-input")
        with os.fdopen(os.dup(replacement), "wb") as writer:
            writer.write(screened)
        os.lseek(replacement, 0, os.SEEK_SET)
        os.close(fds[0])
        fds[0] = replacement

    def _within_the_workspaces(self, path: object) -> bool:
        return isinstance(path, str) and under_the_workspaces(Path(path), self._config.cwd_root)

    def _working_directory(self, cwd: object) -> Path:
        resolved = Path(cwd).resolve() if isinstance(cwd, str) else None
        if resolved is not None and resolved.is_dir() and self._within_the_workspaces(cwd):
            return resolved
        msg = f"working directory {cwd!r} is not under {self._config.cwd_root}"
        raise RefusedError(msg)

    def _t3(self, argv: list[str], env: dict[str, str], cwd: Path, grant: Grant) -> child.ChildSpec:
        route = classify(argv)
        if route.via is not Via.BRIDGED:
            reason = route.hint or ("run it in the slot" if route.via is Via.LOCAL else "it is not served from a slot")
            msg = f"t3 {' '.join(argv)} is {route.via}: {reason}"
            raise RefusedError(msg)
        self._require_the_runs_phase(route, argv, grant)
        checkouts = own_checkouts(grant.checkouts)
        served_cwd = self._served_directory(cwd, checkouts)
        argv = self._agent_form(argv, route)
        if (refusal := reach_refusal(argv, served_cwd, checkouts)) is not None:
            msg = f"t3 {' '.join(argv)}: {refusal}"
            raise RefusedError(msg)
        if route.serves:
            # The slot names no target: the worker serves the command the route names, for the run's own ticket.
            given = {word.partition("=")[0] for word in argv if word.startswith("-")}
            if HELP_FLAG in given:
                return child.ChildSpec((*self._config.t3_command, *route.serves.split(), HELP_FLAG), env, served_cwd)
            if unknown := sorted(given - SERVED_FLAGS - _LEFT_OUT):
                msg = f"t3 {' '.join(argv)}: a run's push takes no {', '.join(unknown)}, so nothing was pushed"
                raise RefusedError(msg)
            argv = [*route.serves.split(), *grant.ticket_refs[:1], *(SERVED_FLAGS & given)]
            route = classify(argv)
        argv = self._for_the_runs_own(route, argv, grant)
        if on_behalf_argv.rebuilds(argv, route):
            try:
                argv = on_behalf_argv.worker_argv(argv, route, run_task=grant.task_id)
            except on_behalf_argv.NotTheRunsToSetError as exc:
                raise RefusedError(str(exc)) from exc
        return child.ChildSpec((*self._config.t3_command, *argv), env, served_cwd)

    def _served_directory(self, cwd: Path, checkouts: tuple[Path, ...]) -> Path:
        """The child runs in the run's own checkout; a run with none, or above them all, in an empty folder."""
        if is_inside(cwd, checkouts):
            return cwd
        if checkouts and cwd != self._config.cwd_root.resolve():
            msg = f"t3 is served from this run's own checkout only ({', '.join(map(str, checkouts))}), not {cwd}"
            raise RefusedError(msg)
        nowhere = self._config.directory / NO_CHECKOUT_DIR_NAME
        nowhere.mkdir(mode=0o555, exist_ok=True)
        return nowhere

    @staticmethod
    def _agent_form(argv: list[str], route: Route) -> list[str]:
        rest = arguments_after(argv, route)
        head = argv[: len(argv) - len(rest)]
        try:
            return [*head, *agent_form(" ".join(command_words(head)), rest)]
        except ProviderReachingFormError as exc:
            raise RefusedError(str(exc)) from exc

    @staticmethod
    def _require_the_runs_phase(route: Route, argv: list[str], grant: Grant) -> None:
        """A route kept for one phase serves only a run the worker minted for that phase; the slot cannot claim it.

        A verdict-review run is served no write (``t3_routes.writes_refused_to_a_review_run``).
        """
        if route.phase and grant.phase != route.phase:
            msg = f"t3 {' '.join(argv)} is served to a {route.phase} run only: {route.hint or 'not to this run'}"
            raise RefusedError(msg)
        if grant.phase in route.refused_phases:
            msg = f"t3 {' '.join(argv)} is not served to a {grant.phase} run: {REVIEW_RUN_WRITES_NOTHING}"
            raise RefusedError(msg)
        if route.phase and route.asker == ADMIN_ASKER and COLLEAGUE_ARG in grant.mcp_flags:
            msg = f"t3 {' '.join(argv)} is served to an admin's {route.phase} run only: {route.hint}"
            raise RefusedError(msg)

    @staticmethod
    def _for_the_runs_own(route: Route, argv: list[str], grant: Grant) -> list[str]:
        """*argv* for a command bound to the run's own task or ticket, its ticket named by the row number."""
        colleague = COLLEAGUE_ARG in grant.mcp_flags
        if route.bound is None or (grant.phase in route.any_ticket_for and not colleague):
            return argv
        own = RunOwn(grant.task_id, grant.ticket_pk, frozenset(grant.ticket_refs))
        rest = arguments_after(argv, route)
        first = rest[0] if rest else ""
        match route.bound:
            case Bound.MESSAGE:
                filing = (FILING_ROW_KIND, first)
                named = first if first.isascii() and first.isdecimal() else ""
                named = named if any(umbrella_row(ref) == filing for ref in own.ticket_refs) else ""
            case Bound.TASK:
                named = first if own.owns_task(first) else ""
            case Bound.TICKET:
                named = own.ticket_named(first)
        if named and route.step_name is not None:
            step = Step(route.step_name, next((word for word in rest[1:] if word != SEPARATOR), ""))
            if refusal := run_step_refusal(step, phase=grant.phase):
                msg = f"t3 {' '.join(argv)}: {refusal}"
                raise RefusedError(msg)
        if named:
            return [*argv[: len(argv) - len(rest)], named, *rest[1:]]
        msg = f"t3 {' '.join(argv)} acts on this run's own {route.bound} only: name it as the first argument"
        raise RefusedError(msg)

    def _hook(self, argv: list[str], slot_env: object, env: dict[str, str], cwd: Path) -> child.ChildSpec:
        if not argv or not all(HOOK_ARGUMENT.fullmatch(argument) for argument in argv[1:]):
            msg = "a hook takes a script path and plain-word arguments"
            raise RefusedError(msg)
        if any(_is_transport_option(argument) for argument in argv[1:]):
            msg = "a hook run through the bridge takes no transport override"
            raise RefusedError(msg)
        if slot_env and not isinstance(slot_env, dict):
            msg = "a hook environment must be an object"
            raise RefusedError(msg)
        forwarded = {
            name: value
            for name, value in (slot_env if isinstance(slot_env, dict) else {}).items()
            if name in HOOK_ENV_NAMES and self._within_the_workspaces(value)
        }
        plugin_env = {**env, **forwarded, "CLAUDE_PLUGIN_ROOT": str(self._config.src_dir)}
        return child.ChildSpec((self._config.python, str(self._image_script(argv[0])), *argv[1:]), plugin_env, cwd)

    def _image_script(self, slot_path: str) -> Path:
        parts = Path(slot_path).parts
        for directory in HOOK_DIRECTORIES:
            candidate = self._config.src_dir.joinpath(*directory, parts[-1])
            in_a_hook_directory = parts[-len(directory) - 1 : -1] == directory
            if in_a_hook_directory and HOOK_NAME.fullmatch(parts[-1]) and candidate.is_file():
                return candidate
        msg = f"{slot_path!r} is not a hook script this image carries"
        raise RefusedError(msg)


_serving: list[BridgeServer] = []


def is_serving(socket_path: Path) -> bool:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
        probe.settimeout(HANDSHAKE_SECONDS)
        try:
            probe.connect(str(socket_path))
        except OSError:
            return False
    return True


def ensure_serving(config: BridgeConfig) -> BridgeServer | None:
    if is_serving(config.socket_path):
        return None
    server = BridgeServer(config, config.grants)
    _serving.append(server)
    return server


def stop_serving() -> None:
    while _serving:
        _serving.pop().stop()
