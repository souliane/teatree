"""Operator verbs on the worker socket are refused to the worker's own agent processes."""

import asyncio
import json
import os
import socket
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.agents.live_client import LiveClient
from teatree.agents.live_control import MAX_STEER_WAIT_SECONDS, LiveFence, LiveTask
from teatree.agents.live_coordinator_controls import DatabaseControls
from teatree.agents.live_ingress import (
    IngressRefusedError,
    OperatorIngress,
    PeerCredentials,
    PeerRole,
    classify_peer,
    peer_credentials,
)
from teatree.agents.live_mailbox import LiveMailboxBroker
from teatree.agents.live_registry import LiveSessionRegistry
from teatree.core.modelkit.phase_tools import VERDICT_REVIEW_PHASES
from teatree.core.models import LiveControlCommand, SessionCommand, Task, TaskAttempt, Ticket
from teatree.core.models.usage_window_state import LIMIT_PARKED_PREFIX, OPERATOR_PAUSED_PREFIX
from teatree.utils.env import RUN_TASK_ENV
from tests.factories import SessionFactory, TicketFactory
from tests.teatree_agents._live_owner import OwnerLoop

_AGENT_CHILD = """
import asyncio, json, socket, sys
from pathlib import Path
from teatree.mcp.agent_mailbox import MailboxClient

socket_path, token = Path(sys.argv[1]), sys.stdin.readline().strip()
peers = asyncio.run(MailboxClient(socket_path, token).peers())
raw = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
raw.connect(str(socket_path))
raw.sendall(json.dumps({"method": "live.list"}).encode() + b"\\n")
answer = json.loads(raw.makefile().readline())
relay = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
relay.connect(str(socket_path))
relay.sendall(json.dumps({"method": "relay.peers"}).encode() + b"\\n")
relay_answer = json.loads(relay.makefile().readline())
print(json.dumps({"peers": peers, "live_list": answer, "relay_peers": relay_answer}))
"""


@pytest.fixture
def broker() -> Iterator[LiveMailboxBroker]:
    with LiveMailboxBroker(runtime_dir=Path(tempfile.mkdtemp(prefix="t3i-", dir="/tmp"))) as running:
        yield running


def test_an_agent_child_is_refused_operator_verbs_but_keeps_its_mailbox(broker: LiveMailboxBroker) -> None:
    agent = broker.register(room="ticket-1", harness="claude_sdk", label="coder")
    broker.register(room="ticket-1", harness="claude_sdk", label="reviewer")
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}

    completed = subprocess.run(
        [sys.executable, "-c", _AGENT_CHILD, str(agent.socket_path)],
        input=agent.token,
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
        env=env,
    )

    answer = json.loads(completed.stdout)
    assert [peer["label"] for peer in answer["peers"]] == ["reviewer"]
    assert answer["live_list"]["code"] == "permission_denied"
    assert "result" not in answer["live_list"]
    assert answer["relay_peers"]["code"] == "permission_denied"


def _proc_tree(root: Path, parents: dict[int, int]) -> Path:
    for pid, parent in parents.items():
        (root / str(pid)).mkdir()
        (root / str(pid) / "status").write_text(f"Name:\tx\nPPid:\t{parent}\nUid:\t1000\n", encoding="utf-8")
    return root


@pytest.mark.parametrize(
    ("credentials", "expected"),
    [
        pytest.param(PeerCredentials(pid=7, uid=1000), PeerRole.OPERATOR, id="the-worker-itself"),
        pytest.param(PeerCredentials(pid=0, uid=1000), PeerRole.OPERATOR, id="another-pid-namespace"),
        pytest.param(PeerCredentials(pid=300, uid=1000), PeerRole.OPERATOR, id="exec-session-outside-the-worker"),
        pytest.param(PeerCredentials(pid=200, uid=1000), PeerRole.AGENT, id="grandchild-of-the-worker"),
        pytest.param(PeerCredentials(pid=200, uid=1001), PeerRole.REFUSED, id="another-uid"),
        pytest.param(PeerCredentials(pid=999, uid=1000), PeerRole.REFUSED, id="unreadable-proc"),
        pytest.param(None, PeerRole.REFUSED, id="no-peer-credentials"),
    ],
)
def test_peer_classification(tmp_path: Path, credentials: PeerCredentials | None, expected: PeerRole) -> None:
    proc = _proc_tree(tmp_path, {1: 0, 7: 1, 100: 7, 200: 100, 300: 0})

    assert classify_peer(credentials, worker_pid=7, own_uid=1000, proc_root=proc) is expected


def test_credentials_are_read_from_a_connected_unix_socket() -> None:
    left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    with left, right:
        assert peer_credentials(left) == PeerCredentials(pid=os.getpid(), uid=os.getuid())
    assert peer_credentials(None) is None


def _served_by_an_operator(method: str, request: dict[str, object]) -> object:
    registry = LiveSessionRegistry()
    ingress = OperatorIngress(lambda: registry, worker_pid=os.getpid())
    left, right = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    with left, right:
        return asyncio.run(ingress.serve(method, {"method": method, **request}, left))


_STEER = {
    "task": 7,
    "text": "use docs/x.md",
    "command_id": "c-1",
    "attempt": "attempt-1",
    "generation": "generation-1",
    "wait_seconds": 5,
}


@pytest.mark.parametrize(
    ("method", "request_fields", "refusal"),
    [
        pytest.param("live.inspect", {}, "positive integer task", id="no-task"),
        pytest.param("live.inspect", {"task": 0}, "positive integer task", id="task-zero"),
        pytest.param("live.inspect", {"task": True}, "positive integer task", id="task-bool"),
        pytest.param("live.inspect", {"task": "7"}, "positive integer task", id="task-string"),
        pytest.param("live.steer", {**_STEER, "text": ""}, "non-empty text", id="empty-text"),
        pytest.param("live.follow_up", {**_STEER, "text": ""}, "non-empty text", id="follow-up-empty-text"),
        pytest.param("live.steer", {**_STEER, "text": 5}, "non-empty text", id="text-not-a-string"),
        pytest.param("live.steer", {**_STEER, "command_id": ""}, "1-128 byte command_id", id="empty-command-id"),
        pytest.param("live.steer", {**_STEER, "command_id": "é" * 65}, "1-128 byte command_id", id="over-128-bytes"),
        pytest.param("live.steer", {**_STEER, "attempt": None}, "attempt and generation fence", id="no-attempt"),
        pytest.param("live.steer", {**_STEER, "generation": None}, "attempt and generation fence", id="no-generation"),
        pytest.param("live.steer", {**_STEER, "wait_seconds": 0}, "wait must be within", id="no-wait"),
        pytest.param("live.steer", {**_STEER, "wait_seconds": 900.5}, "wait must be within", id="wait-over-cap"),
        pytest.param("live.steer", {**_STEER, "wait_seconds": True}, "wait must be within", id="wait-bool"),
        pytest.param("live.steer", {**_STEER, "wait_seconds": "5"}, "wait must be within", id="wait-string"),
        pytest.param(
            "live.steer",
            {**_STEER, "generation": 3},
            "attempt and generation fence",
            id="fence-generation-type",
        ),
        pytest.param("live.kill", {"task": 7}, "Unknown live method", id="unknown-verb"),
    ],
)
def test_a_malformed_operator_request_is_refused_before_any_session_is_touched(
    method: str, request_fields: dict[str, object], refusal: str
) -> None:
    with pytest.raises(ValueError, match=refusal):
        _served_by_an_operator(method, request_fields)


def test_a_request_at_every_bound_reaches_the_registry() -> None:
    boundary = {**_STEER, "command_id": "c" * 128, "wait_seconds": MAX_STEER_WAIT_SECONDS}

    receipt = _served_by_an_operator("live.steer", boundary)

    assert receipt == {
        "command_id": "c" * 128,
        "task": 7,
        "outcome": "rejected",
        "code": "unknown_session",
        "mode": "active",
        "accepted_at": None,
        "channel": None,
    }


def test_a_valid_follow_up_reaches_the_registry() -> None:
    receipt = _served_by_an_operator("live.follow_up", _STEER)
    assert receipt == {
        "command_id": "c-1",
        "task": 7,
        "outcome": "rejected",
        "code": "unknown_session",
        "mode": "active",
        "accepted_at": None,
        "channel": None,
    }


def test_live_pause_reaches_the_registry_and_is_refused_to_an_agent_child() -> None:
    receipt = _served_by_an_operator("live.pause", _STEER)
    assert isinstance(receipt, dict)
    assert receipt["code"] == "unknown_session"

    ingress = OperatorIngress(LiveSessionRegistry, worker_pid=os.getpid())
    with (
        patch("teatree.agents.live_ingress.classify_peer", return_value=PeerRole.AGENT),
        pytest.raises(IngressRefusedError) as refused,
    ):
        asyncio.run(ingress.serve("live.pause", {"method": "live.pause", **_STEER}, None))
    assert refused.value.code.value == "permission_denied"


def test_a_legacy_worker_generation_is_a_valid_fence_value() -> None:
    request = {**_STEER, "attempt": "worker|session|time", "generation": ""}

    receipt = _served_by_an_operator("live.follow_up", request)

    assert isinstance(receipt, dict)
    assert receipt["code"] == "unknown_session"


def test_operator_socket_carries_the_claim_and_worker_generation_of_the_selected_session(tmp_path: Path) -> None:
    class Session:
        def __init__(self) -> None:
            self.delivered: list[str] = []

        async def steer(self, text: str, *, input_id: str, wait: float) -> None:
            self.delivered.append(text)

        async def interrupt(self) -> None:
            return None

    registry = LiveSessionRegistry()
    task = LiveTask(7, 3, "coding", "claude_sdk", "m", LiveFence("new", "worker-b"))
    session = Session()
    ingress = OperatorIngress(lambda: registry, worker_pid=os.getpid())
    with LiveMailboxBroker(runtime_dir=tmp_path, ingress=ingress), OwnerLoop(registry, task, session):
        client = LiveClient(live_dir=tmp_path)
        for old in (
            {"attempt": "old", "generation": "worker-b"},
            {"attempt": "new", "generation": "worker-a"},
        ):
            request = {"method": "live.steer", **_STEER, **old}
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connected:
                connected.connect(str(next(iter(client.workers()))))
                connected.sendall(json.dumps(request).encode() + b"\n")
                stale = json.loads(connected.makefile("rb").readline())["result"]
            assert stale["code"] == "stale_command"
        current = client.steer(task.pk, "current", command_id="current", wait=1)

    assert current["outcome"] == "accepted_current_turn"
    assert len(session.delivered) == 1


@pytest.mark.parametrize("phase", sorted(VERDICT_REVIEW_PHASES))
def test_an_operator_steer_is_delivered_in_every_verdict_review_phase(phase: str) -> None:
    class Session:
        def __init__(self) -> None:
            self.delivered: list[str] = []

        async def steer(self, text: str, *, input_id: str, wait: float) -> None:
            self.delivered.append(text)

        async def interrupt(self) -> None:
            return None

    registry = LiveSessionRegistry()
    session = Session()
    ingress = OperatorIngress(lambda: registry, worker_pid=os.getpid())
    with tempfile.TemporaryDirectory(prefix="t3i-", dir="/tmp") as runtime:
        live_dir = Path(runtime)
        task = LiveTask(7, 3, phase, "claude_sdk", "m", LiveFence("a", "g"))
        with LiveMailboxBroker(runtime_dir=live_dir, ingress=ingress), OwnerLoop(registry, task, session):
            receipt = LiveClient(live_dir=live_dir).steer(7, "check the migration too", command_id="c-1", wait=1)

    assert receipt["outcome"] == "accepted_current_turn"
    assert len(session.delivered) == 1


_PHASES = {42: "coordinating", 44: "coordinating", 7: "coding"}
_COORDINATOR_TASK = 42


@dataclass
class _PhasesOnly:
    phases: dict[int, str]
    records: list[tuple[int, int, str, str, str | None]] = field(default_factory=list)
    colleague_turns: frozenset[int] = frozenset()

    def asker_may_control(self, coordinator_pk: int) -> bool:
        return coordinator_pk not in self.colleague_turns

    def phase(self, task_pk: int) -> str | None:
        return self.phases.get(task_pk)

    def resume(self, task_pk: int) -> dict[str, object]:
        return {"task": task_pk, "outcome": "resumed", "code": None, "mode": "active"}

    def open_record(self, issuer: int, task_pk: int, verb: str, request: dict[str, object]) -> int:
        self.records.append((issuer, task_pk, verb, "", None))
        return len(self.records) - 1

    def settle_record(self, record: int, outcome: str, code: str | None) -> None:
        issuer, task_pk, verb, _outcome, _code = self.records[record]
        self.records[record] = (issuer, task_pk, verb, outcome, code)


def _worker_tree(proc_root: Path, *, spawned_task: int, own_environ: bytes = b"") -> Path:
    """Worker 7 spawned child 100 with *spawned_task*; the caller 200 descends from it with *own_environ*."""
    proc = _proc_tree(proc_root, {1: 0, 7: 1, 100: 7, 200: 100})
    (proc / "100" / "environ").write_bytes(f"HOME=/w\0{RUN_TASK_ENV}={spawned_task}\0".encode())
    if own_environ:
        (proc / "200" / "environ").write_bytes(own_environ)
    return proc


def _coordinator_ingress(
    proc_root: Path,
    *,
    spawned_task: int = _COORDINATOR_TASK,
    own_claim: int | None = None,
    phases: dict[int, str] | None = None,
    colleague_turns: frozenset[int] = frozenset(),
) -> OperatorIngress:
    own = f"{RUN_TASK_ENV}={own_claim}\0".encode() if own_claim is not None else b""
    proc = _worker_tree(proc_root, spawned_task=spawned_task, own_environ=own)
    known = _PHASES if phases is None else phases
    controls = _PhasesOnly(known, colleague_turns=colleague_turns)
    return OperatorIngress(LiveSessionRegistry, worker_pid=7, proc_root=proc, controls=controls)


def _serve_as(ingress: OperatorIngress, method: str, request: dict[str, object], *, pid: int = 200) -> object:
    with (
        patch("teatree.agents.live_ingress.peer_credentials", return_value=PeerCredentials(pid=pid, uid=1000)),
        patch("teatree.agents.live_ingress.os.getuid", return_value=1000),
    ):
        return asyncio.run(ingress.serve(method, {"method": method, **request}, None))


_CONTROL_METHODS = ["live.steer", "live.follow_up", "live.pause"]
_STEERABLE = ["planning", "coding", "testing", "e2e", "debugging"]
_GATED = ["reviewing", "critic_reviewing", "e2e_reviewing", "shipping", "requesting_review", "answering"]


class TestTheCoordinatorsRun:
    """The coordinator's run lists, inspects and pauses the tasks of other phases, and steers the implementing ones."""

    def test_the_coordinators_run_lists_sessions(self, tmp_path: Path) -> None:
        assert not _serve_as(_coordinator_ingress(tmp_path), "live.list", {})

    def test_the_coordinators_run_inspects_a_session(self, tmp_path: Path) -> None:
        with pytest.raises(IngressRefusedError) as refused:
            _serve_as(_coordinator_ingress(tmp_path), "live.inspect", {"task": 9})

        assert refused.value.code.value == "unknown_session"

    @pytest.mark.parametrize(
        ("method", "phase"),
        [("live.steer", phase) for phase in _STEERABLE]
        + [(method, "coding") for method in _CONTROL_METHODS if method != "live.steer"],
    )
    def test_the_coordinators_run_reaches_an_implementing_task_through_the_fenced_registry(
        self, tmp_path: Path, method: str, phase: str
    ) -> None:
        ingress = _coordinator_ingress(tmp_path, phases={**_PHASES, 7: phase})

        receipt = _serve_as(ingress, method, {**_STEER, "task": 7})

        assert isinstance(receipt, dict)
        assert (receipt["task"], receipt["code"]) == (7, "unknown_session")

    @pytest.mark.parametrize(
        ("method", "phase"),
        [("live.steer", phase) for phase in _GATED] + [("live.follow_up", _GATED[0])],
    )
    def test_the_coordinators_run_sends_no_text_into_a_gated_phase(
        self, tmp_path: Path, method: str, phase: str
    ) -> None:
        ingress = _coordinator_ingress(tmp_path, phases={**_PHASES, 7: phase})

        with pytest.raises(IngressRefusedError) as refused:
            _serve_as(ingress, method, {**_STEER, "task": 7})

        assert refused.value.code.value == "permission_denied"
        assert f"task 7 is in phase {phase}" in str(refused.value)

    @pytest.mark.parametrize("phase", _GATED)
    def test_the_coordinators_run_pauses_a_task_of_a_gated_phase(self, tmp_path: Path, phase: str) -> None:
        ingress = _coordinator_ingress(tmp_path, phases={**_PHASES, 7: phase})

        receipt = _serve_as(ingress, "live.pause", {**_STEER, "task": 7})

        assert isinstance(receipt, dict)
        assert receipt["code"] == "unknown_session"

    @pytest.mark.parametrize("method", _CONTROL_METHODS)
    def test_the_coordinators_run_keeps_the_fence_and_the_request_checks(self, tmp_path: Path, method: str) -> None:
        with pytest.raises(ValueError, match="attempt and generation fence"):
            _serve_as(_coordinator_ingress(tmp_path), method, {**_STEER, "task": 7, "attempt": None})

    @pytest.mark.parametrize("method", ["live.steer", "live.pause", "live.resume"])
    def test_the_coordinators_run_never_acts_on_a_coordinating_task(self, tmp_path: Path, method: str) -> None:
        with pytest.raises(IngressRefusedError) as refused:
            _serve_as(_coordinator_ingress(tmp_path), method, {**_STEER, "task": 44})

        assert refused.value.code.value == "permission_denied"
        assert "coordinating" in str(refused.value)

    @pytest.mark.parametrize("method", ["live.list", "live.steer", "live.resume"])
    def test_another_run_is_refused_every_verb(self, tmp_path: Path, method: str) -> None:
        with pytest.raises(IngressRefusedError) as refused:
            _serve_as(_coordinator_ingress(tmp_path, spawned_task=43), method, {**_STEER, "task": 7})

        assert refused.value.code.value == "permission_denied"

    @pytest.mark.parametrize("method", ["live.list", "live.steer", "live.resume"])
    def test_a_process_cannot_claim_the_coordinators_task_for_itself(self, tmp_path: Path, method: str) -> None:
        ingress = _coordinator_ingress(tmp_path, spawned_task=43, own_claim=_COORDINATOR_TASK)

        with pytest.raises(IngressRefusedError) as refused:
            _serve_as(ingress, method, {**_STEER, "task": 7})

        assert refused.value.code.value == "permission_denied"

    def test_a_process_with_no_spawn_task_is_refused_the_active_verbs(self, tmp_path: Path) -> None:
        ingress = _coordinator_ingress(tmp_path)
        (tmp_path / "100" / "environ").write_bytes(b"HOME=/w\0")

        with pytest.raises(IngressRefusedError) as refused:
            _serve_as(ingress, "live.steer", {**_STEER, "task": 7})

        assert refused.value.code.value == "permission_denied"

    @pytest.mark.parametrize("phase", ["coordinating", "reviewing"])
    def test_an_operator_still_steers_any_phase(self, tmp_path: Path, phase: str) -> None:
        ingress = _coordinator_ingress(tmp_path, phases={**_PHASES, 7: phase})

        receipt = _serve_as(ingress, "live.steer", {**_STEER, "task": 7}, pid=7)

        assert isinstance(receipt, dict)
        assert receipt["code"] == "unknown_session"


class TestTheCoordinatorsResumeAndRecords:
    """The coordinator is known by its spawn, never by its own env, and each control it issues is recorded."""

    def _ingress(self, proc_root: Path, controls: _PhasesOnly, *, own_environ: bytes = b"") -> OperatorIngress:
        proc = _worker_tree(proc_root, spawned_task=_COORDINATOR_TASK, own_environ=own_environ)
        return OperatorIngress(LiveSessionRegistry, worker_pid=7, proc_root=proc, controls=controls)

    def test_the_coordinators_run_resumes_a_task_of_a_gated_phase(self, tmp_path: Path) -> None:
        controls = _PhasesOnly({**_PHASES, 7: "reviewing"})

        receipt = _serve_as(self._ingress(tmp_path, controls), "live.resume", {"task": 7})

        assert isinstance(receipt, dict)
        assert receipt["outcome"] == "resumed"

    def test_a_cleared_environment_still_leaves_the_coordinator_refused_a_coordinating_task(
        self, tmp_path: Path
    ) -> None:
        controls = _PhasesOnly(_PHASES)

        with pytest.raises(IngressRefusedError) as refused:
            _serve_as(self._ingress(tmp_path, controls, own_environ=b"HOME=/w\0"), "live.resume", {"task": 44})

        assert refused.value.code.value == "permission_denied"

    def test_a_steer_is_recorded_with_its_issuer_and_outcome(self, tmp_path: Path) -> None:
        controls = _PhasesOnly(_PHASES)

        _serve_as(self._ingress(tmp_path, controls), "live.steer", {**_STEER, "task": 7})

        assert controls.records == [(_COORDINATOR_TASK, 7, "live.steer", "rejected", "unknown_session")]

    def test_a_refused_steer_is_recorded_as_refused(self, tmp_path: Path) -> None:
        controls = _PhasesOnly({**_PHASES, 7: "reviewing"})

        with pytest.raises(IngressRefusedError):
            _serve_as(self._ingress(tmp_path, controls), "live.steer", {**_STEER, "task": 7})

        assert controls.records == [(_COORDINATOR_TASK, 7, "live.steer", "rejected", "permission_denied")]

    def test_an_operators_command_is_not_recorded_here(self, tmp_path: Path) -> None:
        controls = _PhasesOnly(_PHASES)

        _serve_as(self._ingress(tmp_path, controls), "live.steer", {**_STEER, "task": 7}, pid=7)

        assert controls.records == []


class TestAColleaguesTurnControlsNothing:
    @pytest.mark.parametrize("method", ["live.steer", "live.follow_up", "live.pause", "live.resume"])
    def test_a_coordinator_run_answering_a_colleague_is_refused_every_control_verb(
        self, tmp_path: Path, method: str
    ) -> None:
        ingress = _coordinator_ingress(tmp_path, colleague_turns=frozenset({_COORDINATOR_TASK}))
        request = {"task": 7, "text": "x", "command_id": "c-1"}

        with pytest.raises(IngressRefusedError) as refused:
            _serve_as(ingress, method, request)

        assert refused.value.code.value == "permission_denied"
        assert "not an admin" in str(refused.value)

    def test_the_same_run_answering_an_admin_resumes_a_paused_task(self, tmp_path: Path) -> None:
        receipt = _serve_as(_coordinator_ingress(tmp_path), "live.resume", {"task": 7})

        assert receipt == {"task": 7, "outcome": "resumed", "code": None, "mode": "active"}


class TheDatabaseControls(TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.ticket = TicketFactory()
        self.controls = DatabaseControls()

    def _task(self, phase: str, *, parked: str = "", ticket: Ticket | None = None) -> Task:
        ticket = ticket or self.ticket
        task = Task.objects.create(
            ticket=ticket,
            session=SessionFactory(ticket=ticket),
            phase=phase,
            status=Task.Status.PENDING,
            not_before=datetime.now(UTC) + timedelta(days=365) if parked else None,
        )
        if parked:
            TaskAttempt.objects.create(task=task, exit_code=1, error=f"{parked}parked")
        return task

    def test_resume_releases_an_operator_pause(self) -> None:
        task = self._task("coordinating", parked=OPERATOR_PAUSED_PREFIX)

        receipt = self.controls.resume(task.pk)

        task.refresh_from_db()
        assert receipt == {"task": task.pk, "outcome": "resumed", "code": None, "mode": "active"}
        assert task.not_before is None

    def test_resume_refuses_a_task_that_is_not_paused(self) -> None:
        task = self._task("coding")

        assert self.controls.resume(task.pk)["code"] == "not_paused"

    def test_resume_leaves_a_task_parked_for_another_reason(self) -> None:
        task = self._task("coding", parked=LIMIT_PARKED_PREFIX)
        parked_until = task.not_before

        assert self.controls.resume(task.pk)["code"] == "not_paused"
        task.refresh_from_db()
        assert task.not_before == parked_until

    def test_resume_refuses_an_unknown_task(self) -> None:
        assert self.controls.resume(999_999)["code"] == "unknown_task"

    def test_only_a_task_recorded_as_an_admin_turn_may_control(self) -> None:
        unrecorded, colleague, admin = (self._task("coordinating", ticket=TicketFactory()) for _ in range(3))
        colleague.merge_slack_origin(asker_level="colleague")
        admin.merge_slack_origin(asker_level="admin")

        assert not self.controls.asker_may_control(unrecorded.pk)
        assert not self.controls.asker_may_control(colleague.pk)
        assert self.controls.asker_may_control(admin.pk)
        assert not self.controls.asker_may_control(999_999)

    def test_phase_reads_the_task_row(self) -> None:
        assert (self.controls.phase(self._task("testing").pk), self.controls.phase(999_999)) == ("testing", None)

    def test_a_record_keeps_issuer_text_and_outcome_and_is_no_session_command(self) -> None:
        issuer, target = self._task("coordinating"), self._task("coding")

        record = self.controls.open_record(
            issuer.pk, target.pk, "live.steer", {"text": "use docs/x.md", "command_id": "c-1"}
        )
        self.controls.settle_record(record, "accepted_current_turn", None)

        [row] = LiveControlCommand.objects.all()
        assert (row.issued_by_id, row.target_task_pk, row.verb, row.text) == (
            issuer.pk,
            target.pk,
            "steer",
            "use docs/x.md",
        )
        assert (row.command_id, row.outcome, row.code) == ("c-1", "accepted_current_turn", "")
        assert not SessionCommand.objects.exists()

    def test_a_pause_record_keeps_no_text(self) -> None:
        issuer, target = self._task("coordinating"), self._task("reviewing")

        self.controls.open_record(issuer.pk, target.pk, "live.pause", {"text": "pause", "command_id": "p-1"})

        assert LiveControlCommand.objects.get().text == ""
