"""The signed hand-over of one agent run to its pod's runner, and the seat the run is placed on."""

import socket
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TypedDict

from teatree.agent_sandbox import protocol, trust
from teatree.agent_sandbox.demand import takes_a_large_place
from teatree.core.managers_admission import ADMIN_COORDINATING_SEATS, RunPlaces
from teatree.core.modelkit.loop_run_registry import LOOP_RUN_KINDS
from teatree.core.modelkit.loop_runs import LOOP_RUN_NUMBER, loop_run_leases, periodic_loop_kind
from teatree.core.modelkit.loop_runs import RUN_LEASE_PREFIX as LEASE_PREFIX
from teatree.core.modelkit.task_failure_taxonomy import NO_SANDBOX_SLOT_TEXT
from teatree.deploy_roles import in_control_plane

TIMED_OUT_STATUS = 124
DEFAULT_TAIL_BYTES = 1024 * 1024
HELLO_SECONDS = 3.0
STDIO = (0, 1, 2)
#: A job seat's number starts with this, so its lease label (the seat's number) stays a valid label value.
JOB_SEAT_NUMBER = "job-"
HOOK_SEAT_NUMBER = "job-hook-"
#: The coordinator's place's number starts with this, for the same reason.
COORDINATOR_RUN_NUMBER = "coordinator-"
#: A large place's number starts with this: its Job's pod takes the run template's large size.
LARGE_SEAT_NUMBER = "large-"
LEASE_SETTING = "FACTORY_AGENT_LEASE"
#: The conversation a run continues, naming the one transcripts folder of the store its pod mounts.
SESSION_SETTING = "FACTORY_AGENT_SESSION"
#: Set by the worker from its own instance name, never configured: the label its run Jobs carry.
INSTANCE_SETTING = "FACTORY_AGENT_INSTANCE"


class RunRequest(TypedDict):
    """What the worker asks a runner to run, signed as it is sent."""

    target: str
    argv: list[str]
    env: dict[str, str]
    cwd: str


class NoIdleSlotError(RuntimeError):
    @classmethod
    def under(cls, root: Path, *, waited: float | None = None, because: str = "") -> "NoIdleSlotError":
        after = "" if waited is None else f" after {waited:g}s"
        reason = f": {because}" if because else ""
        return cls(f"{NO_SANDBOX_SLOT_TEXT} under {root}{after}{reason}")


class SeatWaitError(NoIdleSlotError):
    """Every seat stayed held for the whole wait: no Job was asked for, and nothing ran or was lost."""


class RunRefusedError(RuntimeError):
    pass


class RunLostError(RuntimeError):
    """The run had been handed to its slot when the runner went away, so it is retried like an interruption."""


class SlotLostMidRunError(NoIdleSlotError):
    """The slot's pod went away after the run was handed to it."""


class RunTimedOutError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class RunTerms:
    wait_seconds: float = 0.0
    stdio: Sequence[int] = STDIO
    run_seconds: float | None = None


IMMEDIATELY = RunTerms()


@dataclass(frozen=True, slots=True)
class CaptureLimits:
    wait_seconds: float
    run_seconds: float | None = None
    tail_bytes: int = DEFAULT_TAIL_BYTES


@dataclass(frozen=True, slots=True)
class Seat:
    name: str
    owner: str
    seconds: int

    @property
    def number(self) -> str:
        return self.name.removeprefix(LEASE_PREFIX)

    @property
    def large(self) -> bool:
        return self.number.startswith(LARGE_SEAT_NUMBER)

    def as_env(self) -> dict[str, str]:
        return {LEASE_SETTING: f"{self.name} {self.owner} {self.seconds}"}

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> "Seat | None":
        match env.get(LEASE_SETTING, "").split():
            case [name, owner, seconds] if seconds.isdigit():
                return cls(name, owner, int(seconds))
            case _:
                return None


class SeatPool(StrEnum):
    """The seats agent runs take, and apart from them the seats of the worker's own jobs, which no agent run takes."""

    RUNS = "runs"
    JOBS = "jobs"
    #: The jobs' seats a job other than hooks may take: the first ones, so the last stays for hooks.
    JOBS_BESIDE_HOOKS = "jobs-beside-hooks"
    #: The coordinator's own place, wherever runs are placed: no other run takes it and no run limit counts it.
    COORDINATOR = "coordinator"
    #: One place per registered loop kind, apart from the work places: neither pool waits behind the other.
    LOOP = "loop"
    #: A run with a larger pod request still takes one measured place.
    LARGE = "large"

    @classmethod
    def of_phase(cls, phase: str | None, env: Mapping[str, str] | None = None, *, loop_duty: str = "") -> "SeatPool":
        """The pool a task run takes when it is not the resident coordinator."""
        if periodic_loop_kind(phase, loop_duty) is not None:
            return cls.LOOP
        return cls.LARGE if takes_a_large_place(phase, env) else cls.RUNS

    @property
    def prefix(self) -> str:
        match self:
            case SeatPool.JOBS:
                return LEASE_PREFIX + HOOK_SEAT_NUMBER
            case SeatPool.JOBS_BESIDE_HOOKS:
                return LEASE_PREFIX + JOB_SEAT_NUMBER
            case SeatPool.COORDINATOR:
                return LEASE_PREFIX + COORDINATOR_RUN_NUMBER
            case SeatPool.LOOP:
                return LEASE_PREFIX + LOOP_RUN_NUMBER
            case SeatPool.LARGE:
                return LEASE_PREFIX + LARGE_SEAT_NUMBER
            case SeatPool.RUNS:
                return LEASE_PREFIX

    def owns(self, name: str) -> bool:
        number = name.removeprefix(self.prefix)
        return name.startswith(self.prefix) and (
            number in LOOP_RUN_KINDS if self is SeatPool.LOOP else number.isdigit()
        )

    def lease_names(self, env: Mapping[str, str] | None = None, *, kind: str | None = None) -> list[str]:
        if not in_control_plane(env):
            return []
        if self is SeatPool.LOOP:
            leases = loop_run_leases()
            return list(leases.values()) if kind is None else [leases[kind]] if kind in leases else []
        count = ADMIN_COORDINATING_SEATS if self is SeatPool.COORDINATOR else RunPlaces.available()
        names = [f"{self.prefix}{i}" for i in range(1, count + 1)]
        return names[::-1] if self is SeatPool.JOBS else names

    def eligible(self, names: list[str]) -> list[str]:
        if self is SeatPool.JOBS_BESIDE_HOOKS and len(names) > 1:
            return names[:-1]
        return names

    def free_places(self, names: list[str], holders: Mapping[str, str], *, places: RunPlaces | None = None) -> int:
        if self in {SeatPool.COORDINATOR, SeatPool.LOOP}:
            return len(set(names) - holders.keys())
        if self in {SeatPool.JOBS, SeatPool.JOBS_BESIDE_HOOKS}:
            hooks = sum(SeatPool.JOBS.owns(key) for key in holders)
            others = sum(SeatPool.JOBS_BESIDE_HOOKS.owns(key) for key in holders)
            return min(len(names) - hooks - others, len(self.eligible(names)) - others)
        count = len(names) if places is None else places.task_count(len(names))
        return count - sum(SeatPool.RUNS.owns(key) or SeatPool.LARGE.owns(key) for key in holders)


def request_of(target: str, argv: Sequence[str], env: Mapping[str, str], cwd: Path) -> RunRequest:
    request: RunRequest = {"target": target, "argv": list(argv), "env": dict(env), "cwd": str(cwd)}
    return request


def greeted(address: Path, *, run: str = "") -> tuple[socket.socket, bytes] | None:
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    conn.settimeout(HELLO_SECONDS)
    try:
        conn.connect(str(address))
        hello, _fds = protocol.recv_frame(conn)
        nonce = bytes.fromhex(str(hello["nonce"]))
        if run and hello.get("run") != run:
            conn.close()
            return None
    except (OSError, protocol.FrameError, KeyError, ValueError):
        conn.close()
        return None
    conn.settimeout(None)
    return conn, nonce


def hand_over(conn: socket.socket, nonce: bytes, private_key: Path, request: RunRequest, terms: RunTerms) -> None:
    signature = trust.sign(private_key, nonce + protocol.canonical(request))
    protocol.send_frame(conn, {"signature": signature.hex(), "request": request}, fds=terms.stdio)


def exit_status_of(conn: socket.socket, run_seconds: float | None) -> int:
    conn.settimeout(run_seconds)
    try:
        answer, _fds = protocol.recv_frame(conn)
    except protocol.FrameError as exc:
        if isinstance(exc.__cause__, TimeoutError):
            msg = f"the run was still going after {run_seconds:g}s"
            raise RunTimedOutError(msg) from exc
        msg = f"the slot's runner went away without an exit status: {exc}"
        raise RunLostError(msg) from exc
    if "lost" in answer:
        raise RunLostError(str(answer["lost"]))
    if "refused" in answer:
        raise RunRefusedError(str(answer["refused"]))
    return int(str(answer["exit"]))
