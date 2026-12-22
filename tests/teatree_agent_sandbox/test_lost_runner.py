"""A lost run can retry with the last known memory reading."""

import json
import logging
import socket
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest
from claude_agent_sdk import ProcessError

from teatree.agent_sandbox import cgroup_memory, client, dispatch, job_placement
from teatree.agent_sandbox.cgroup_memory import MemoryRecorder
from teatree.agent_sandbox.placement import RunLostError, RunRefusedError, Seat
from tests._agent_sandbox_job_kit import FakeCluster, running_pods
from tests._agent_sandbox_kit import running_slot

PEAK = 3221225472
LOST_RUN = "agent-run-0000a1f0"


@pytest.fixture
def cgroup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "cgroup"
    directory.mkdir()
    (directory / "memory.peak").write_text(f"{PEAK}\n")
    (directory / "memory.events").write_text("low 0\nhigh 0\nmax 4\noom 1\noom_kill 1\n")
    monkeypatch.setattr(cgroup_memory, "CGROUP_DIR", directory)
    return directory


@pytest.fixture
def pod(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, db: None) -> Iterator[FakeCluster]:
    del db
    with running_pods(tmp_path, monkeypatch) as cluster:
        for name, value in Seat("run-lease:1", "task:1", 60).as_env().items():
            monkeypatch.setenv(name, value)
        monkeypatch.setenv("FACTORY_AGENT_WORKSPACES_ROOT", str(cluster.slot.config.cwd_root))
        monkeypatch.chdir(cluster.slot.cwd)
        yield cluster


class TestARunnerThatGoesAwayMidRun:
    @pytest.mark.parametrize("killed", [False, True])
    def test_the_client_reports_a_lost_slot_naming_it_and_the_memory_last_recorded(
        self, pod: FakeCluster, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], *, killed: bool
    ) -> None:
        pod.pods = "vanish"
        if killed:
            pod.pod_status = {"containerStatuses": [{"state": {"terminated": {"reason": "OOMKilled"}}}]}
        monkeypatch.setattr(job_placement, "new_run_name", lambda: LOST_RUN)
        (run_folder := pod.slot.root / LOST_RUN).mkdir()
        (run_folder / cgroup_memory.RECORD_NAME).write_text(json.dumps({"peak_bytes": PEAK, "oom_kills": 1}))

        status = client.main(["python", "pass"])

        said = capfd.readouterr().err
        assert status == client.EX_TEMPFAIL
        if killed:
            assert f"pod {LOST_RUN} was OOMKilled" in said
        else:
            assert f"runner lost in pod {LOST_RUN}" in said
            assert "(container restarted?)" in said
        assert f"peak {PEAK} bytes, oom_kill 1" in said
        assert "refused" not in said
        assert dispatch.SlotSeats.lost(ProcessError("the client ended", exit_code=status))

    def test_a_lost_runner_is_not_a_refusal(self) -> None:
        assert not issubclass(RunLostError, RunRefusedError)


class TestTheMemoryOfARunIsRecorded:
    @pytest.mark.usefixtures("cgroup")
    def test_the_runner_leaves_its_container_peak_and_kills_beside_its_socket_when_a_run_ends(self) -> None:
        with running_slot() as slot:
            served = slot.client("python", "pass")

            assert served.returncode == 0, served.stderr
            assert json.loads((slot.slot_dir / cgroup_memory.RECORD_NAME).read_text()) == {
                "peak_bytes": PEAK,
                "oom_kills": 1,
                "final": True,
            }
            assert cgroup_memory.note(slot.slot_dir) == f"; last memory recorded: peak {PEAK} bytes, oom_kill 1"

    @pytest.mark.parametrize("code", [0, 7])
    def test_the_peak_is_published_before_the_worker_can_delete_the_job(
        self, cgroup: Path, monkeypatch: pytest.MonkeyPatch, code: int
    ) -> None:
        observed = []
        send = socket.socket.sendall
        monkeypatch.setattr(cgroup_memory, "SAMPLE_SECONDS", 60)
        final_peak = PEAK + 4096

        def observe(sock: socket.socket, data: bytes, flags: int = 0) -> None:
            if data.startswith(b'{"exit":'):
                observed.append(cgroup_memory.note(slot.slot_dir))
            send(sock, data, flags)

        with running_slot() as slot:
            monkeypatch.setattr(socket.socket, "sendall", observe)
            result = slot.client(
                "python",
                f"from pathlib import Path; Path({str(cgroup / 'memory.peak')!r}).write_text({str(final_peak)!r}); "
                f"raise SystemExit({code})",
            )

        assert result.returncode == code
        assert observed == [f"; last memory recorded: peak {final_peak} bytes, oom_kill 1"]

    @pytest.mark.usefixtures("cgroup")
    @pytest.mark.parametrize("code", [0, 7])
    def test_worker_records_the_peak_with_the_run_and_outcome(
        self, pod: FakeCluster, caplog: pytest.LogCaptureFixture, code: int
    ) -> None:
        with caplog.at_level(logging.INFO, logger=job_placement.__name__):
            assert client.main(["python", f"raise SystemExit({code})"]) == code
            [name] = pod.deleted

        assert f"pod {name} exited {code}; last memory recorded: peak {PEAK} bytes, oom_kill 1" in caplog.messages

    @pytest.mark.parametrize("bad", ["null", "[]", '{"peak_bytes":null,"oom_kills":0}'])
    def test_an_unusable_measurement_never_replaces_the_run_result(self, tmp_path: Path, bad: str) -> None:
        (tmp_path / cgroup_memory.RECORD_NAME).write_text(bad)
        assert not cgroup_memory.note(tmp_path)

    def test_a_container_that_shows_no_memory_files_leaves_no_record(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(cgroup_memory, "CGROUP_DIR", tmp_path / "no-cgroup")
        record = tmp_path / cgroup_memory.RECORD_NAME

        with MemoryRecorder(record):
            pass

        assert not record.exists()
        assert cgroup_memory.note(tmp_path) == ""

    @pytest.mark.usefixtures("cgroup")
    def test_the_figures_are_written_while_the_run_is_still_going(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(cgroup_memory, "SAMPLE_SECONDS", 0.05)
        record = tmp_path / cgroup_memory.RECORD_NAME

        with MemoryRecorder(record):
            threading.Event().wait(0.5)
            assert json.loads(record.read_text())["peak_bytes"] == PEAK
