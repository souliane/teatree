"""With runs placed in Jobs, a run starts its own Job on its seat, ends with it, and a lost pod is a lost seat."""

import asyncio
import json
import logging
import socket
import threading
from collections.abc import Iterator
from datetime import timedelta
from functools import partial
from pathlib import Path
from unittest.mock import patch

import pytest
from django.test import TestCase
from django.utils import timezone

from teatree.agent_sandbox import cgroup_memory, client, dispatch, kube_api, run_directories, worker_lane
from teatree.agent_sandbox.job_placement import (
    INSTANCE_LABEL,
    LEASE_LABEL,
    LEASE_OWNER_ANNOTATION,
    NODE_LABEL,
    RUN_LABEL,
    JobPlacement,
    lost_because,
)
from teatree.agent_sandbox.kube_api import PORT_SETTING, KubeApi, KubeApiError
from teatree.agent_sandbox.placement import (
    CaptureLimits,
    NoIdleSlotError,
    RunLostError,
    RunRefusedError,
    Seat,
    SeatPool,
    SlotLostMidRunError,
)
from teatree.agent_sandbox.probe import agent_isolation_row
from teatree.agent_sandbox.run_directories import new_run_name, run_directory
from teatree.agent_sandbox.runner import RUN_NAME_SETTING
from teatree.box_probe.box_probe_rows import State
from teatree.core.modelkit.phases import COORDINATING_PHASE
from teatree.core.models import LoopLease, Session, Task, Ticket
from teatree.core.runtime_host import KUBERNETES_HOST_VARIABLE
from teatree.types import AskerLevel
from tests._agent_sandbox_job_kit import FakeCluster, running_pods
from tests._git_repo import make_git_repo, run_git

PRINT_DONE = ["python", "import sys; print('done in the job'); sys.exit(3)"]
LIMITS = CaptureLimits(wait_seconds=5.0)


@pytest.fixture
def cluster(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[FakeCluster]:
    with running_pods(tmp_path, monkeypatch) as fake:
        yield fake


_BOX = "vm-box"


def _task() -> Task:
    ticket = Ticket.objects.create(overlay="t3-teatree", issue_url="https://example.test/work_items/1")
    return Task.objects.create(
        ticket=ticket, session=Session.objects.create(ticket=ticket, agent_id="coding"), phase="coding"
    )


class TestARunInAJob(TestCase):
    @pytest.fixture(autouse=True)
    def _cluster(self, cluster: FakeCluster, monkeypatch: pytest.MonkeyPatch) -> None:
        self.cluster = cluster
        self.monkeypatch = monkeypatch

    def test_a_held_seat_runs_its_command_in_a_job_of_its_own_that_is_deleted_after(self) -> None:
        status, output = dispatch.SlotSeats.capture(PRINT_DONE, cwd=self.cluster.slot.cwd, limits=LIMITS)

        assert (status, output) == (3, "done in the job\n")
        [(name, job)] = self.cluster.jobs.items()
        assert self.cluster.deleted == [name]
        assert job["metadata"]["labels"] == {RUN_LABEL: "true", LEASE_LABEL: "1", INSTANCE_LABEL: _BOX}
        assert job["metadata"]["annotations"][LEASE_OWNER_ANNOTATION].startswith(dispatch.HOLD_OWNER)
        assert job["spec"]["backoffLimit"] == 0
        assert 0 < job["spec"]["activeDeadlineSeconds"] <= LIMITS.wait_seconds + dispatch.LIFETIME_MARGIN_SECONDS
        pod = job["spec"]["template"]["spec"]
        assert (pod["restartPolicy"], pod["automountServiceAccountToken"]) == ("Never", False)
        assert pod["serviceAccountName"] == "agent-run"
        assert not LoopLease.objects.filter(name__startswith=dispatch.LEASE_PREFIX).exclude(owner="").exists()

    def test_a_shell_command_of_a_run_runs_in_its_pod_and_its_status_and_output_come_back(self) -> None:
        shell = worker_lane.SlotShell(partial(dispatch.SlotSeats.capture_on, Seat("run-lease:1", "owner", 600)))

        status, output = asyncio.run(
            shell.run("echo from-the-slot; exit 3", cwd=self.cluster.slot.cwd, env={}, seconds=30)
        )

        assert (status, output.strip()) == (3, "from-the-slot")

    def test_a_pod_evicted_mid_run_is_a_lost_seat_the_task_tries_again(self) -> None:
        self.cluster.pods = "vanish"
        self.cluster.pod_status = {"phase": "Failed", "reason": "Evicted", "message": "the node ran low on memory"}

        with pytest.raises(SlotLostMidRunError, match="was Evicted"):
            dispatch.SlotSeats.capture(PRINT_DONE, cwd=self.cluster.slot.cwd, limits=LIMITS)

    def test_a_runner_that_went_away_on_a_live_pod_is_still_refused_not_retried(self) -> None:
        self.cluster.pods = "vanish"
        self.cluster.pod_status = {
            "phase": "Failed",
            "containerStatuses": [{"state": {"terminated": {"reason": "Error", "exitCode": 137}}}],
        }

        with pytest.raises(RunLostError, match="without an exit status"):
            dispatch.SlotSeats.capture(PRINT_DONE, cwd=self.cluster.slot.cwd, limits=LIMITS)

    def test_memory_killed_run_can_resume_from_the_same_checkout(self) -> None:
        checkout = make_git_repo(self.cluster.slot.cwd)
        (checkout / "committed.txt").write_text("local change", encoding="utf-8")
        run_git(checkout, "add", "committed.txt")
        run_git(checkout, "commit", "-m", "local change")
        head = run_git(checkout, "rev-parse", "HEAD")
        (checkout / "unfinished.txt").write_text("work to resume", encoding="utf-8")
        self.cluster.pods = "vanish"
        self.cluster.pod_status = {
            "phase": "Failed",
            "containerStatuses": [{"name": "run", "state": {"terminated": {"reason": "OOMKilled", "exitCode": 137}}}],
        }

        with pytest.raises(SlotLostMidRunError, match="OOMKilled"):
            dispatch.SlotSeats.capture(PRINT_DONE, cwd=checkout, limits=LIMITS)

        self.cluster.pods = "serve"
        self.cluster.pod_status = {"phase": "Running"}
        status, out = dispatch.SlotSeats.capture(
            ["python", "from pathlib import Path; print(Path('unfinished.txt').read_text())"],
            cwd=checkout,
            limits=LIMITS,
        )
        assert (status, out.strip()) == (0, "work to resume")
        assert run_git(checkout, "rev-parse", "HEAD") == head

    def test_memory_killed_before_connect_is_named_in_the_wait_reason(self) -> None:
        self.cluster.pods = "silent"
        self.cluster.pod_status = {
            "phase": "Failed",
            "containerStatuses": [{"name": "run", "state": {"terminated": {"reason": "OOMKilled"}}}],
        }
        with pytest.raises(NoIdleSlotError, match="OOMKilled"):
            dispatch.SlotSeats.capture(PRINT_DONE, cwd=self.cluster.slot.cwd, limits=CaptureLimits(wait_seconds=0.1))

    def test_the_job_carries_its_run_name_and_seat_and_stays_on_the_workers_node(self) -> None:
        self.cluster.worker_node = "node-7"

        dispatch.SlotSeats.capture(PRINT_DONE, cwd=self.cluster.slot.cwd, limits=LIMITS)

        [(name, job)] = self.cluster.jobs.items()
        pod = job["spec"]["template"]["spec"]
        env = {var["name"]: var["value"] for var in pod["containers"][0]["env"]}
        assert env[RUN_NAME_SETTING] == name
        assert Seat.from_env(env) is not None
        assert pod["nodeSelector"] == {NODE_LABEL: "node-7"}

    def test_a_worker_pod_naming_no_node_refuses_the_run_and_starts_no_job(self) -> None:
        self.cluster.worker_node = ""

        with pytest.raises(RunRefusedError, match="names no node"):
            dispatch.SlotSeats.capture(PRINT_DONE, cwd=self.cluster.slot.cwd, limits=LIMITS)
        assert self.cluster.jobs == {}

    def test_a_worker_pod_that_cannot_be_read_parks_the_run_as_the_template_read_does(self) -> None:
        self.cluster.worker_node = None

        with pytest.raises(NoIdleSlotError, match="answered 404"):
            dispatch.SlotSeats.capture(PRINT_DONE, cwd=self.cluster.slot.cwd, limits=LIMITS)
        assert self.cluster.jobs == {}

    def test_a_template_that_sets_a_variable_from_a_secret_is_refused(self) -> None:
        secret = {"name": "TOKEN", "valueFrom": {"secretKeyRef": {"name": "bot", "key": "token"}}}
        self.cluster.template["spec"]["containers"][0]["env"] = [secret]

        with pytest.raises(RunRefusedError, match="sets TOKEN"):
            dispatch.SlotSeats.capture(PRINT_DONE, cwd=self.cluster.slot.cwd, limits=LIMITS)
        assert self.cluster.jobs == {}

    def test_a_cluster_that_refuses_the_job_parks_the_run_and_the_probe_names_why(self) -> None:
        self.cluster.refuse_with = 403

        with pytest.raises(NoIdleSlotError, match="answered 403"):
            dispatch.SlotSeats.capture(PRINT_DONE, cwd=self.cluster.slot.cwd, limits=LIMITS)
        self.monkeypatch.setenv(*Seat("run-lease:1", "task:1", 60).as_env().popitem())
        assert client.main(["claude", "-p", "hi"]) == client.EX_TEMPFAIL
        row = agent_isolation_row()
        assert row.state == State.WARN
        assert "answered 403" in row.detail

    def test_a_pod_that_never_listens_is_deleted_and_the_run_parks(self) -> None:
        self.cluster.pods = "none"
        self.cluster.pod_status = {"phase": "Pending", "reason": "Unschedulable", "message": "exceeded quota"}

        with pytest.raises(NoIdleSlotError, match="Pending Unschedulable exceeded quota"):
            dispatch.SlotSeats.capture(PRINT_DONE, cwd=self.cluster.slot.cwd, limits=CaptureLimits(wait_seconds=0.3))
        assert self.cluster.deleted == list(self.cluster.jobs)

    def test_a_template_that_mounts_a_secret_is_refused(self) -> None:
        template = self.cluster.template
        template["spec"]["volumes"] = [{"name": "tokens", "secret": {"secretName": "example-tokens"}}]

        with pytest.raises(RunRefusedError, match="'tokens' from a secret"):
            dispatch.SlotSeats.capture(PRINT_DONE, cwd=self.cluster.slot.cwd, limits=LIMITS)
        assert self.cluster.jobs == {}

    def test_a_runner_answering_for_another_run_is_passed_over(self) -> None:
        stale = {
            "metadata": {"name": "agent-run-0000dead"},
            "spec": {"template": {"metadata": {"labels": {LEASE_LABEL: "1"}}}},
        }
        self.cluster.vanishing_pod(stale)

        status, _output = dispatch.SlotSeats.capture(PRINT_DONE, cwd=self.cluster.slot.cwd, limits=LIMITS)

        assert status == 3

    def test_a_run_without_a_seat_is_refused_before_any_job_starts(self) -> None:
        placement = JobPlacement.from_env(self.cluster.slot.environment)

        with pytest.raises(RunRefusedError, match="needs the seat"):
            placement.run("python", ["pass"], env={}, cwd=self.cluster.slot.cwd)
        assert self.cluster.jobs == {}


class TestJobsTheWorkerNoLongerOwns(TestCase):
    @pytest.fixture(autouse=True)
    def _cluster(self, cluster: FakeCluster) -> None:
        self.cluster = cluster

    def _job(self, name: str, owner: str, lease: str = "1") -> None:
        self.cluster.jobs[name] = {
            "metadata": {
                "name": name,
                "labels": {RUN_LABEL: "true", LEASE_LABEL: lease},
                "annotations": {LEASE_OWNER_ANNOTATION: owner},
            }
        }

    def test_the_claim_deletes_a_job_whose_owner_holds_no_seat_and_keeps_the_one_that_does(self) -> None:
        holder = _task()
        assert dispatch.SlotSeats.promise(f"{dispatch.TASK_OWNER}{holder.pk}", lease_seconds=600)
        self._job("agent-run-1-orphan", "task:999999")
        self._job("agent-run-1-live", f"{dispatch.TASK_OWNER}{holder.pk}")
        Task.objects.filter(pk=holder.pk).update(
            status=Task.Status.CLAIMED, lease_expires_at=timezone.now() + timedelta(hours=1)
        )

        dispatch.SlotSeats.gate()

        assert self.cluster.deleted == ["agent-run-1-orphan"]

    def test_a_smaller_measurement_does_not_make_a_live_high_numbered_pod_an_orphan(self) -> None:
        assert LoopLease.objects.acquire(f"{dispatch.LEASE_PREFIX}9", owner="hold:high", lease_seconds=600)
        self._job("agent-run-9-high", "hold:high", lease="9")
        self._job("agent-run-9-ended", "hold:ended", lease="9")
        with patch("teatree.core.admission.measured_runtime._fresh_state", return_value={"count": 1}):
            dispatch.SlotSeats.gate()

        assert self.cluster.deleted == ["agent-run-9-ended"]

    def test_the_claim_removes_the_folders_finished_runs_handed_back_and_keeps_the_others(self) -> None:
        root = self.cluster.slot.root
        finished = run_directory(root, new_run_name())
        finished.mkdir()

        with patch.object(run_directories, "FINISHED_KEEP_SECONDS", -60.0):
            dispatch.SlotSeats.gate()

        assert not finished.exists()
        assert self.cluster.slot.slot_dir.is_dir()

    def test_the_claim_keeps_a_running_job_of_the_workers_own_and_deletes_an_orphaned_one(self) -> None:
        with dispatch.SlotSeats.held("hold:hooks", lease_seconds=600, pool=SeatPool.JOBS):
            seat = dispatch.SlotSeats.seat_of("hold:hooks")
            assert seat is not None
            self._job("agent-run-2-hooks", "hold:hooks", lease=seat.number)
            self._job("agent-run-3-orphan", "hold:gone", lease=seat.number)

            dispatch.SlotSeats.gate()

        assert self.cluster.deleted == ["agent-run-3-orphan"]

    def test_the_claim_keeps_the_coordinators_running_job_on_its_own_place(self) -> None:
        coordinator = _task()
        Task.objects.filter(pk=coordinator.pk).update(
            phase=COORDINATING_PHASE,
            slack_origin={"asker_level": AskerLevel.ADMIN},
            status=Task.Status.CLAIMED,
            lease_expires_at=timezone.now() + timedelta(hours=1),
        )
        owner = f"{dispatch.TASK_OWNER}{coordinator.pk}"
        assert dispatch.SlotSeats.promise(owner, lease_seconds=600, pool=SeatPool.COORDINATOR)
        seat = dispatch.SlotSeats.seat_of(owner)
        assert seat is not None
        self._job("agent-run-4-coordinator", owner, lease=seat.number)

        dispatch.SlotSeats.gate()

        assert self.cluster.deleted == []

    def test_a_cluster_that_cannot_be_read_still_admits_the_claim_and_leaves_the_run_to_report_it(self) -> None:
        self.cluster.refuse_with = 403

        assert dispatch.SlotSeats.gate()(_task()) == ""

    def test_after_a_restart_the_seat_of_a_task_whose_claim_lapsed_is_freed_and_its_job_deleted(self) -> None:
        ended = _task()
        assert dispatch.SlotSeats.promise(f"{dispatch.TASK_OWNER}{ended.pk}", lease_seconds=600)
        self._job("agent-run-1-before-restart", f"{dispatch.TASK_OWNER}{ended.pk}")

        dispatch.SlotSeats.gate()

        assert self.cluster.deleted == ["agent-run-1-before-restart"]


def test_only_the_current_runner_termination_counts_when_the_pod_has_sidecars() -> None:
    killed = {"terminated": {"reason": "OOMKilled", "exitCode": 137}}
    runner = {"name": "agent-run", "state": {"running": {}}, "lastState": killed}
    sibling = {"name": "helper", "state": killed}
    pod = {"status": {"containerStatuses": [sibling, runner]}}
    assert lost_because(pod) == ""
    runner["state"] = killed
    assert lost_because(pod) == "OOMKilled"


def test_a_seat_crosses_the_process_boundary_whole() -> None:
    seat = Seat("run-lease:4", "hold:eval-1f", 960)

    assert Seat.from_env(seat.as_env()) == seat
    assert Seat.from_env({}) is None
    assert seat.number == "4"


def test_a_lost_pod_reads_from_its_reason_or_its_disruption_condition() -> None:
    assert lost_because({"status": {"reason": "Evicted"}}) == "Evicted"
    assert (
        lost_because(
            {
                "status": {
                    "conditions": [{"type": "DisruptionTarget", "status": "True", "reason": "PreemptionByScheduler"}]
                }
            }
        )
        == "PreemptionByScheduler"
    )
    assert lost_because({"status": {"phase": "Failed"}}) == ""


def test_the_api_is_reached_without_the_egress_proxy(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    received: list[bytes] = []
    server = socket.create_server(("127.0.0.1", 0))

    def answer() -> None:
        conn, _ = server.accept()
        with conn:
            received.append(conn.recv(4096))
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}")

    threading.Thread(target=answer, daemon=True).start()
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    (tmp_path / "token").write_text("t")

    api = KubeApi(f"http://127.0.0.1:{server.getsockname()[1]}", "factory", tmp_path / "token", ca_path=None)

    assert api.call("GET", "/api/v1/namespaces/{namespace}/pods") == {}
    assert received[0].startswith(b"GET /api/v1/namespaces/factory/pods HTTP/1.1")
    server.close()


def test_an_error_whose_body_is_no_json_object_is_still_a_kube_api_error(tmp_path: Path) -> None:
    server = socket.create_server(("127.0.0.1", 0))

    def answer() -> None:
        conn, _ = server.accept()
        with conn:
            conn.recv(4096)
            conn.sendall(b"HTTP/1.1 500 Internal Server Error\r\nContent-Length: 2\r\n\r\n[]")

    threading.Thread(target=answer, daemon=True).start()
    (tmp_path / "token").write_text("t")
    api = KubeApi(f"http://127.0.0.1:{server.getsockname()[1]}", "factory", tmp_path / "token", ca_path=None)

    with pytest.raises(KubeApiError, match="answered 500 to GET"):
        api.call("GET", "/api/v1/namespaces/{namespace}/pods")
    server.close()


def test_in_a_cluster_the_api_is_the_service_address_reached_as_the_mounted_account(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(kube_api, "SERVICE_ACCOUNT_DIR", tmp_path)

    with pytest.raises(KubeApiError, match="not in a cluster"):
        KubeApi.in_cluster({})
    with pytest.raises(KubeApiError, match="no service account is mounted"):
        KubeApi.in_cluster({KUBERNETES_HOST_VARIABLE: "127.0.0.1"})
    (tmp_path / "namespace").write_text("factory\n")
    (tmp_path / "token").write_text("t")
    api = KubeApi.in_cluster({KUBERNETES_HOST_VARIABLE: "127.0.0.1", PORT_SETTING: "6443"})

    assert api == KubeApi("https://127.0.0.1:6443", "factory", tmp_path / "token", tmp_path / "ca.crt")
    with pytest.raises(KubeApiError, match="did not answer GET /api/v1/namespaces/factory/pods"):
        api.call("GET", "/api/v1/namespaces/{namespace}/pods")


@pytest.mark.django_db
class TestRunMemory:
    @pytest.mark.parametrize("exit_code", [0, 3])
    def test_worker_records_the_final_peak_of_a_finished_run(
        self,
        cluster: FakeCluster,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        exit_code: int,
    ) -> None:
        peak = 23456789
        (tmp_path / "memory.peak").write_text(str(peak))
        (tmp_path / cgroup_memory.MEMORY_EVENTS).write_text("oom_kill 0\n")
        monkeypatch.setattr(cgroup_memory, "CGROUP_DIR", tmp_path)
        with caplog.at_level(logging.INFO, logger=JobPlacement.__module__):
            status, _ = dispatch.SlotSeats.capture(
                ["python", f"raise SystemExit({exit_code})"], cwd=cluster.slot.cwd, limits=LIMITS
            )
        assert status == exit_code
        (name,) = cluster.jobs
        assert any(name in line and str(peak) in line for line in caplog.messages)

    def test_completed_run_keeps_peak_when_events_are_absent(
        self, cluster: FakeCluster, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        (tmp_path / "memory.peak").write_text("713")
        monkeypatch.setattr(cgroup_memory, "CGROUP_DIR", tmp_path)
        with caplog.at_level(logging.INFO, logger=JobPlacement.__module__):
            status, _ = dispatch.SlotSeats.capture(["python", "pass"], cwd=cluster.slot.cwd, limits=LIMITS)
        assert status == 0
        assert any("peak 713 bytes, oom_kill unknown" in line for line in caplog.messages)

    def test_only_the_sample_taken_when_the_run_ended_is_reported_as_final(self, tmp_path: Path) -> None:
        record = tmp_path / cgroup_memory.RECORD_NAME
        record.write_text(json.dumps({"peak_bytes": 100, "oom_kills": 0, "final": False}))
        assert cgroup_memory.note(tmp_path).endswith("peak 100 bytes, oom_kill 0 (final peak unconfirmed)")
        record.write_text(json.dumps({"peak_bytes": 900, "oom_kills": 0, "final": True}))
        assert cgroup_memory.note(tmp_path) == "; last memory recorded: peak 900 bytes, oom_kill 0"
