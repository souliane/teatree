"""Operator-side client for the live sessions every worker on this host publishes.

A worker's socket file is removed only when nothing listens on it (``ECONNREFUSED``); any other
failure is reported against its name and the file is left alone. Reachability describes the latest
worker search. A task missing from a partial list may still be on an unreadable worker.
"""

import json
import socket
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple, NotRequired, TypedDict, cast

from teatree.agents import live_mailbox
from teatree.agents.live_control import DEFAULT_STEER_WAIT_SECONDS, SessionFacts
from teatree.agents.live_federation import WorkerSocketOwner
from teatree.agents.live_receipt import ReceiptPayload
from teatree.types import RawAPIDict

_CONNECT_SECONDS = 5.0
_PASSIVE_SECONDS = 10.0
_STEER_GRACE_SECONDS = 20.0
_MAX_RESPONSE_BYTES = 4_000_000


class WorkerSessionFacts(SessionFacts):
    worker: str


class LiveRequest(TypedDict):
    method: str
    task: NotRequired[int]
    text: NotRequired[str]
    command_id: NotRequired[str]
    wait_seconds: NotRequired[float]
    attempt: NotRequired[str]
    generation: NotRequired[str]


class FenceOverride(NamedTuple):
    attempt: str | None = None
    generation: str | None = None


@dataclass(frozen=True)
class _OperatorInput:
    method: str
    task: int
    text: str
    command_id: str
    wait: float
    fence: FenceOverride | None


class LiveOfflineError(Exception):
    """No worker on this host answered, or none is running the task."""


class LiveRefusedError(Exception):
    def __init__(self, message: str, code: str | None) -> None:
        super().__init__(message)
        self.code = code


class LiveDeliveryUnknownError(Exception):
    """The steer was sent but its answer never arrived; it may or may not have been accepted."""


class _UnreachableError(Exception):
    pass


class _AnswerLostError(Exception):
    pass


@dataclass
class LiveClient:
    live_dir: Path | None = None
    unreachable: dict[str, str] = field(default_factory=dict)

    def workers(self) -> list[Path]:
        directory = self.live_dir or live_mailbox.live_dir()
        return sorted(directory.glob("*.sock")) if directory.is_dir() else []

    def _start_scan(self) -> list[Path]:
        self.unreachable.clear()
        return self.workers()

    def sessions(self) -> list[WorkerSessionFacts]:
        """Every live session on every answering worker, each tagged with its worker."""
        rows: list[WorkerSessionFacts] = []
        answered = 0
        for worker in self._start_scan():
            try:
                listed = self._call(worker, {"method": "live.list"}, timeout=_PASSIVE_SECONDS)
            except (_UnreachableError, _AnswerLostError) as exc:
                self.unreachable[worker.stem] = str(exc)
                continue
            answered += 1
            rows.extend({**row, "worker": worker.stem} for row in cast("list[SessionFacts]", listed))
        if not answered:
            raise self._offline()
        return rows

    def inspect(self, task: int) -> WorkerSessionFacts:
        worker = self._owner(task)
        try:
            facts = self._call(worker, {"method": "live.inspect", "task": task}, timeout=_PASSIVE_SECONDS)
        except (_UnreachableError, _AnswerLostError) as exc:
            msg = f"worker {worker.stem} stopped answering: {exc}"
            raise LiveOfflineError(msg) from exc
        return {**cast("SessionFacts", facts), "worker": worker.stem}

    def steer(
        self,
        task: int,
        text: str,
        *,
        command_id: str,
        wait: float = DEFAULT_STEER_WAIT_SECONDS,
        fence: FenceOverride | None = None,
    ) -> ReceiptPayload:
        return self._operator_command(_OperatorInput("live.steer", task, text, command_id, wait, fence))

    def follow_up(
        self,
        task: int,
        text: str,
        *,
        command_id: str,
        wait: float = DEFAULT_STEER_WAIT_SECONDS,
        fence: FenceOverride | None = None,
    ) -> ReceiptPayload:
        return self._operator_command(_OperatorInput("live.follow_up", task, text, command_id, wait, fence))

    def pause(
        self,
        task: int,
        text: str,
        *,
        command_id: str,
        wait: float = DEFAULT_STEER_WAIT_SECONDS,
        fence: FenceOverride | None = None,
    ) -> ReceiptPayload:
        return self._operator_command(_OperatorInput("live.pause", task, text, command_id, wait, fence))

    def resume(self, task: int) -> dict[str, object]:
        """Any answering worker can release a paused task: it has no live session to route by."""
        for worker in self._start_scan():
            try:
                return self._object_answer(worker, {"method": "live.resume", "task": task}, timeout=_PASSIVE_SECONDS)
            except _UnreachableError as exc:
                self.unreachable[worker.stem] = str(exc)
            except _AnswerLostError as exc:
                raise LiveDeliveryUnknownError(str(exc)) from exc
        raise self._offline()

    def _offline(self) -> LiveOfflineError:
        return LiveOfflineError(f"no live worker answered on this host: {self._unread_workers() or 'no worker socket'}")

    def _unread_workers(self) -> str:
        return ", ".join(f"{name} ({why})" for name, why in self.unreachable.items())

    def _object_answer(self, worker: Path, request: LiveRequest, *, timeout: float) -> RawAPIDict:
        answer = self._call(worker, request, timeout=timeout)
        if not isinstance(answer, dict):
            msg = "the worker answered with something other than an object"
            raise _AnswerLostError(msg)
        return answer

    def _operator_command(self, command: _OperatorInput) -> ReceiptPayload:
        row = self._owner_row(command.task)
        if not isinstance(row.get("attempt"), str) or not row["attempt"] or not isinstance(row.get("generation"), str):
            msg = f"worker {row['worker']} is too old for fenced live commands; retry after it restarts"
            raise LiveOfflineError(msg)
        worker = (self.live_dir or live_mailbox.live_dir()) / f"{row['worker']}.sock"
        fence = command.fence or FenceOverride()
        request: LiveRequest = {
            "method": command.method,
            "task": command.task,
            "text": command.text,
            "command_id": command.command_id,
            "wait_seconds": command.wait,
            "attempt": row["attempt"] if fence.attempt is None else fence.attempt,
            "generation": row["generation"] if fence.generation is None else fence.generation,
        }
        try:
            return cast("ReceiptPayload", self._call(worker, request, timeout=command.wait + _STEER_GRACE_SECONDS))
        except _UnreachableError as exc:
            msg = f"worker {worker.stem} stopped answering before the command was sent: {exc}"
            raise LiveOfflineError(msg) from exc
        except _AnswerLostError as exc:
            raise LiveDeliveryUnknownError(str(exc)) from exc

    def _owner(self, task: int) -> Path:
        row = self._owner_row(task)
        return (self.live_dir or live_mailbox.live_dir()) / f"{row['worker']}.sock"

    def _owner_row(self, task: int) -> WorkerSessionFacts:
        for row in self.sessions():
            if row["task"] == task:
                return row
        if self.unreachable:
            msg = f"task {task} was not found on the answering workers. Could not check {self._unread_workers()}"
        else:
            msg = f"task {task} is not running on any live worker on this host"
        raise LiveOfflineError(msg)

    @staticmethod
    def _call(worker: Path, request: LiveRequest, *, timeout: float) -> object:
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        with connection:
            connection.settimeout(_CONNECT_SECONDS)
            try:
                connection.connect(str(worker))
                connection.sendall(json.dumps(request).encode() + b"\n")
            except ConnectionRefusedError as exc:
                WorkerSocketOwner.retire(worker)
                msg = "nothing listens on it; removed"
                raise _UnreachableError(msg) from exc
            except OSError as exc:
                raise _UnreachableError(exc.strerror or type(exc).__name__) from exc
            connection.settimeout(timeout)
            try:
                raw = connection.makefile("rb").readline(_MAX_RESPONSE_BYTES + 1)
            except OSError as exc:
                msg = f"the answer was lost: {exc.strerror or type(exc).__name__}"
                raise _AnswerLostError(msg) from exc
        try:
            response = json.loads(raw) if raw.endswith(b"\n") else None
        except json.JSONDecodeError:
            response = None
        if not isinstance(response, dict) or not ({"result", "error"} & response.keys()):
            msg = "the connection closed before a valid answer arrived"
            raise _AnswerLostError(msg)
        if "error" in response:
            raise LiveRefusedError(str(response["error"]), response.get("code"))
        return response["result"]
