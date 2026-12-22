"""The worker's liveness answer: alive only while a worker of this boot holds its lock and beats fresh."""

import os
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from teatree.core.factory import report as reporting
from teatree.deploy_layout import KUBERNETES_DIR
from teatree.loops import worker_readiness
from teatree.loops.enable_verdict import FleetAdmission
from teatree.loops.worker import _publish_health
from teatree.utils import host_os
from teatree.utils.singleton import WORKER_SINGLETON, current_context, singleton
from tests.teatree_core._reporting_surface import open_surface

GENERATION = "a" * 32


def _ready_boot(folder: Path, generation: str = GENERATION) -> None:
    (folder / "boot-latest").write_text(
        f"status=ready\nstage=ready\ncause=ready\nmissing=\ngeneration={generation}\n", encoding="ascii"
    )


def _beat(
    folder: Path, *, generation: str = GENERATION, age: int = 0, admission: str = "admits", active: int = 1
) -> None:
    (folder / "worker-health").write_text(
        f"generation={generation}\nepoch={int(time.time()) - age}\nadmission={admission}\nactive={active}\n",
        encoding="ascii",
    )


def _raw_beat(folder: Path, text: str) -> None:
    (folder / "worker-health").write_text(text, encoding="ascii")


def _beat_older_than_lock(folder: Path) -> None:
    lock_written = (folder / "worker.pid").stat().st_mtime_ns
    os.utime(folder / "worker-health", ns=(lock_written - 10**9, lock_written - 10**9))


@pytest.fixture
def worker_running(tmp_path: Path) -> Iterator[Path]:
    _ready_boot(tmp_path)
    with (
        patch.dict(os.environ, {"FACTORY_ROLE": "worker"}),
        singleton(WORKER_SINGLETON, pid_path=tmp_path / "worker.pid"),
    ):
        yield tmp_path


@pytest.mark.parametrize(("admission", "active"), [("admits", 1), ("none", 0)])
def test_a_worker_admitting_work_or_switched_off_on_purpose_is_alive(
    worker_running: Path, admission: str, active: int
) -> None:
    _beat(worker_running, admission=admission, active=active)

    assert worker_readiness.ready(worker_running)


NOT_ALIVE: dict[str, Callable[[Path], None]] = {
    "missing-boot": lambda d: (d / "boot-latest").unlink(),
    "pending-boot": lambda d: (d / "boot-latest").write_text("status=pending\ngeneration=" + GENERATION + "\n"),
    "partial-boot": lambda d: (d / "boot-latest").write_text("status=ready\ngeneration=" + GENERATION + "\n"),
    "missing-heartbeat": lambda d: (d / "worker-health").unlink(),
    "stale-heartbeat": lambda d: _beat(d, age=90),
    "stale-off-heartbeat": lambda d: _beat(d, age=90, admission="none", active=0),
    "future-heartbeat": lambda d: _beat(d, age=-90, admission="none", active=0),
    "wrong-generation": lambda d: _beat(d, generation="b" * 32, admission="none", active=0),
    "partial-heartbeat": lambda d: _raw_beat(d, "generation=" + GENERATION + "\nepoch=1\n"),
    "malformed-epoch": lambda d: _raw_beat(
        d, "generation=" + GENERATION + "\nepoch=" + "9" * 350 + "\nadmission=none\nactive=0\n"
    ),
    "degraded": lambda d: _beat(d, admission="degraded", active=0),
    "unreadable-control": lambda d: _beat(d, admission="unreadable", active=0),
    "off-but-active": lambda d: _beat(d, admission="none", active=1),
    "admitting-but-inactive": lambda d: _beat(d, active=0),
    "no-worker-lock": lambda d: (d / "worker.pid").unlink(),
    "heartbeat-older-than-lock": _beat_older_than_lock,
}


@pytest.mark.parametrize("failure", NOT_ALIVE)
def test_anything_short_of_a_fresh_supervised_beat_is_not_alive(worker_running: Path, failure: str) -> None:
    _beat(worker_running, admission="none", active=0)
    NOT_ALIVE[failure](worker_running)

    assert not worker_readiness.ready(worker_running)


def test_a_fresh_beat_with_no_worker_holding_the_lock_is_not_alive(tmp_path: Path) -> None:
    _ready_boot(tmp_path)
    _beat(tmp_path)

    assert not worker_readiness.ready(tmp_path)


def test_a_new_worker_cannot_reuse_the_previous_workers_fresh_beat(tmp_path: Path) -> None:
    _ready_boot(tmp_path)
    with patch.dict(os.environ, {"FACTORY_ROLE": "worker"}):
        with singleton(WORKER_SINGLETON, pid_path=tmp_path / "worker.pid"):
            _beat(tmp_path)
            assert worker_readiness.ready(tmp_path)
        with singleton(WORKER_SINGLETON, pid_path=tmp_path / "worker.pid"):
            _beat_older_than_lock(tmp_path)
            assert not worker_readiness.ready(tmp_path)


def test_an_overlapping_worker_pod_cannot_use_the_predecessors_heartbeat(
    worker_running: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _beat(worker_running)
    assert worker_readiness.ready(worker_running)

    proc = worker_running / "proc"
    namespaces = proc / "self/ns"
    namespaces.mkdir(parents=True)
    other_namespace = "pid:[42]" if current_context().pid_namespace != "pid:[42]" else "pid:[43]"
    (namespaces / "pid").symlink_to(other_namespace)
    monkeypatch.setattr(host_os, "PROC_ROOT", proc)

    assert not worker_readiness.ready(worker_running)


def test_a_lock_held_by_another_role_is_not_the_worker(tmp_path: Path) -> None:
    _ready_boot(tmp_path)
    with (
        patch.dict(os.environ, {"FACTORY_ROLE": "admin"}),
        singleton(WORKER_SINGLETON, pid_path=tmp_path / "worker.pid"),
    ):
        _beat(tmp_path)
        assert not worker_readiness.ready(tmp_path)


def test_the_beat_words_are_the_ones_the_worker_writes() -> None:
    assert (FleetAdmission.ADMITS.value, FleetAdmission.NONE.value) == (worker_readiness.ADMITS, worker_readiness.NONE)


def test_the_probe_runs_as_a_plain_process_and_fails_with_no_worker(tmp_path: Path) -> None:
    env = {key: value for key, value in os.environ.items() if key != "DJANGO_SETTINGS_MODULE"}
    env["T3_WORKER_HEALTH_DIR"] = str(tmp_path)
    probe = subprocess.run(
        [sys.executable, "-P", "-m", "teatree.loops.worker_readiness"], env=env, check=False, capture_output=True
    )

    assert (probe.returncode, probe.stderr) == (1, b"")


def test_kubernetes_uses_the_worker_heartbeat_for_readiness_and_restarts() -> None:
    manifest = Path(__file__).resolve().parents[2] / KUBERNETES_DIR / "base" / "worker.yaml"
    worker = next(
        container
        for document in yaml.safe_load_all(manifest.read_text(encoding="utf-8"))
        if document and document.get("kind") == "Deployment"
        for container in document["spec"]["template"]["spec"]["containers"]
        if container["name"] == "worker"
    )

    restart = worker["livenessProbe"]["exec"]["command"]
    assert restart[-2:] == ["-m", worker_readiness.__name__]
    assert worker["readinessProbe"]["exec"]["command"] == restart


@pytest.mark.parametrize(("admission", "active"), [("admits", True), ("none", False)])
def test_only_completed_ready_polls_check_in_once_per_minute(
    worker_running: Path, monkeypatch: pytest.MonkeyPatch, admission: str, *, active: bool
) -> None:
    monkeypatch.setenv("T3_WORKER_HEALTH_DIR", str(worker_running))
    monkeypatch.setenv("T3_WORKER_HEALTH_GENERATION", GENERATION)
    monkeypatch.setenv("FACTORY_ERROR_REPORT_WORKER_MONITOR", "example-worker")
    monkeypatch.setattr(reporting, "_STATE", reporting._State())
    with (
        contextmanager(open_surface)() as (_, recorder),
        patch.object(recorder, "capture_envelope", wraps=recorder.capture_envelope) as envelopes,
        patch.object(time, "monotonic", return_value=1000) as clock,
    ):
        _publish_health("degraded", active=False)
        clock.return_value += 61
        _publish_health(admission, active=active)
        _publish_health(admission, active=active)
        clock.return_value += 61
        _publish_health(admission, active=active)
        clock.return_value += 61
        _ready_boot(worker_running, generation="b" * 32)
        _publish_health(admission, active=active)

        checkins = [
            item.payload.json
            for call in envelopes.call_args_list
            for item in call.args[0].items
            if item.headers["type"] == "check_in"
        ]
    assert [(item["monitor_slug"], item["status"]) for item in checkins] == [("example-worker", "ok")] * 2
