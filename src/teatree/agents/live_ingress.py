"""Operator verbs on the worker's live socket, authorized by the kernel's view of the caller.

The worker's own descendants are its agents and their tools, so they are refused; the worker
itself, a process outside its tree, or one in another pid namespace is an operator. A process
that deliberately double-forks out of the worker's tree passes — the same trust boundary every
``t3`` command an agent can run already has; the container is the boundary.

One exception: the coordinator's run may list and inspect sessions, pause and resume the tasks of
other phases, and steer or follow up the phases ``live_coordinator_controls`` names; it never acts
on a coordinating task, and each control it issues is recorded. A descendant is the coordinator's when the worker's
direct child it descends from was spawned by the worker with ``FACTORY_TASK_ID`` naming a task in the
coordinating phase (the slot bridge sets that variable from the run's grant, whatever the slot
sends), so no descendant can claim it for itself.
"""

import os
import socket
import struct
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Protocol

from asgiref.sync import sync_to_async

from teatree.agents.live_control import (
    COORDINATOR_PAUSER,
    DEFAULT_STEER_WAIT_SECONDS,
    MAX_STEER_WAIT_SECONDS,
    LiveFence,
    RejectCode,
    SessionFacts,
    pause_text,
)
from teatree.agents.live_coordinator_controls import CONTROL_METHODS, DatabaseControls, LiveControls, target_refusal
from teatree.agents.live_framing import MAX_COMMAND_ID_BYTES
from teatree.agents.live_registry import LiveSessionRegistry, shared_registry
from teatree.core.modelkit.phases import COORDINATING_PHASE
from teatree.utils.env import RUN_TASK_ENV
from teatree.utils.process_tree import MAX_ANCESTRY_HOPS, PROC_ROOT, parent_pid

PASSIVE_METHODS = frozenset({"live.list", "live.inspect"})
TASK_ENV = f"{RUN_TASK_ENV}=".encode()


class PeerRole(StrEnum):
    OPERATOR = "operator"
    AGENT = "agent"
    REFUSED = "refused"


@dataclass(frozen=True, slots=True)
class PeerCredentials:
    pid: int
    uid: int


class IngressRefusedError(Exception):
    def __init__(self, code: RejectCode, message: str) -> None:
        super().__init__(message)
        self.code = code


class PeerSocket(Protocol):
    def getsockopt(self, level: int, optname: int, buflen: int, /) -> bytes: ...


def peer_credentials(sock: PeerSocket | None) -> PeerCredentials | None:
    """The connected peer's pid and uid, or ``None`` where the platform cannot say."""
    option = getattr(socket, "SO_PEERCRED", None)  # Linux-only constant
    if sock is None or option is None:
        return None
    try:
        pid, uid, _gid = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, option, struct.calcsize("3i")))
    except OSError:
        return None
    return PeerCredentials(pid=pid, uid=uid)


def classify_peer(
    credentials: PeerCredentials | None,
    *,
    worker_pid: int,
    own_uid: int,
    proc_root: Path = PROC_ROOT,
) -> PeerRole:
    if credentials is None or credentials.uid != own_uid:
        return PeerRole.REFUSED
    if credentials.pid in {worker_pid, 0}:
        return PeerRole.OPERATOR
    current = credentials.pid
    for _ in range(MAX_ANCESTRY_HOPS):
        parent = parent_pid(current, proc_root)
        if parent is None:
            return PeerRole.REFUSED
        if parent == worker_pid:
            return PeerRole.AGENT
        if parent == 0:
            return PeerRole.OPERATOR
        current = parent
    return PeerRole.REFUSED


def worker_child(credentials: PeerCredentials, *, worker_pid: int, proc_root: Path = PROC_ROOT) -> int | None:
    """The worker's direct child that *credentials*' process descends from (itself included), or ``None``."""
    current = credentials.pid
    for _ in range(MAX_ANCESTRY_HOPS):
        parent = parent_pid(current, proc_root)
        if parent is None or parent == 0:
            return None
        if parent == worker_pid:
            return current
        current = parent
    return None


def spawn_task_id(pid: int, proc_root: Path = PROC_ROOT) -> int | None:
    """The task id the process *pid* was started with, read from the environment the kernel kept for it."""
    try:
        environ = (proc_root / str(pid) / "environ").read_bytes()
    except OSError:
        return None
    value = next((entry.removeprefix(TASK_ENV) for entry in environ.split(b"\0") if entry.startswith(TASK_ENV)), b"")
    return int(value) if value.isdigit() else None


def _task_pk(request: Mapping[str, object]) -> int:
    task = request.get("task")
    if not isinstance(task, int) or isinstance(task, bool) or task <= 0:
        msg = "Live request needs a positive integer task"
        raise ValueError(msg)
    return task


class OperatorIngress:
    """Every live verb for operators; for the coordinator's run, every verb its phase rules let it use."""

    def __init__(
        self,
        registry: Callable[[], LiveSessionRegistry] = shared_registry,
        *,
        worker_pid: int | None = None,
        proc_root: Path = PROC_ROOT,
        controls: LiveControls | None = None,
    ) -> None:
        self._registry = registry
        self._worker_pid = worker_pid if worker_pid is not None else os.getpid()
        self._proc_root = proc_root
        self._controls = controls or DatabaseControls()

    async def serve(self, method: str, request: Mapping[str, object], sock: PeerSocket | None) -> object:
        credentials = peer_credentials(sock)
        role = classify_peer(credentials, worker_pid=self._worker_pid, own_uid=os.getuid(), proc_root=self._proc_root)
        coordinator = (
            await sync_to_async(self._coordinator_task)(credentials)
            if role is PeerRole.AGENT and credentials is not None and method in PASSIVE_METHODS | CONTROL_METHODS
            else None
        )
        if role is not PeerRole.OPERATOR and coordinator is None:
            raise IngressRefusedError(RejectCode.PERMISSION_DENIED, f"Operator verbs are refused to {role.value} peers")
        if method == "live.list":
            return self._registry().sessions()
        if method == "live.inspect":
            return self._inspect(_task_pk(request))
        if method not in CONTROL_METHODS:
            msg = "Unknown live method"
            raise ValueError(msg)
        if coordinator is None:
            return await self._control(method, request)
        return await self._coordinator_control(coordinator, method, request)

    def _coordinator_task(self, credentials: PeerCredentials) -> int | None:
        child = worker_child(credentials, worker_pid=self._worker_pid, proc_root=self._proc_root)
        task = spawn_task_id(child, self._proc_root) if child is not None else None
        return task if task is not None and self._controls.phase(task) == COORDINATING_PHASE else None

    async def _coordinator_control(self, coordinator: int, method: str, request: Mapping[str, object]) -> object:
        task_pk = _task_pk(request)
        if not await sync_to_async(self._controls.asker_may_control)(coordinator):
            raise IngressRefusedError(
                RejectCode.PERMISSION_DENIED,
                "This run answers someone who is not an admin: control verbs are an admin's",
            )
        if method == "live.pause":
            request = {**request, "text": pause_text(COORDINATOR_PAUSER)}
        record = await sync_to_async(self._controls.open_record)(coordinator, task_pk, method, dict(request))
        try:
            receipt = await self._phase_checked_control(method, task_pk, request)
        except IngressRefusedError as exc:
            await sync_to_async(self._controls.settle_record)(record, "rejected", exc.code.value)
            raise
        except ValueError:
            await sync_to_async(self._controls.settle_record)(record, "rejected", "invalid_request")
            raise
        outcome = receipt if isinstance(receipt, dict) else {}
        code = outcome.get("code")
        await sync_to_async(self._controls.settle_record)(
            record, str(outcome.get("outcome") or "unknown_delivery"), code if isinstance(code, str) else None
        )
        return receipt

    async def _phase_checked_control(self, method: str, task_pk: int, request: Mapping[str, object]) -> object:
        if refusal := target_refusal(method, task_pk, await sync_to_async(self._controls.phase)(task_pk)):
            raise IngressRefusedError(RejectCode.PERMISSION_DENIED, refusal)
        return await self._control(method, request)

    async def _control(self, method: str, request: Mapping[str, object]) -> object:
        if method == "live.resume":
            return await sync_to_async(self._controls.resume)(_task_pk(request))
        return await self._operator_command(method, request)

    def _inspect(self, task_pk: int) -> SessionFacts:
        facts = self._registry().facts(task_pk)
        if facts is None:
            raise IngressRefusedError(RejectCode.UNKNOWN_SESSION, f"Task {task_pk} has no live session on this worker")
        return facts

    async def _operator_command(self, method: str, request: Mapping[str, object]) -> object:
        task_pk = _task_pk(request)
        text, command_id = request.get("text"), request.get("command_id")
        attempt, generation = request.get("attempt"), request.get("generation")
        wait = request.get("wait_seconds", DEFAULT_STEER_WAIT_SECONDS)
        if not isinstance(text, str) or not text:
            msg = f"{method} needs non-empty text"
            raise ValueError(msg)
        if not isinstance(command_id, str) or not 0 < len(command_id.encode()) <= MAX_COMMAND_ID_BYTES:
            msg = f"{method} needs a 1-128 byte command_id"
            raise ValueError(msg)
        if not isinstance(attempt, str) or not attempt or not isinstance(generation, str):
            msg = f"{method} needs an attempt and generation fence"
            raise ValueError(msg)
        if not isinstance(wait, (int, float)) or isinstance(wait, bool) or not 0 < wait <= MAX_STEER_WAIT_SECONDS:
            msg = f"{method} wait must be within (0, {MAX_STEER_WAIT_SECONDS:.0f}] seconds"
            raise ValueError(msg)
        registry = self._registry()
        command = {"live.follow_up": registry.follow_up, "live.pause": registry.pause}.get(method, registry.steer)
        receipt = await command(
            task_pk, text, command_id=command_id, wait=float(wait), fence=LiveFence(attempt, generation)
        )
        return receipt.as_payload()
