"""A successor worker generation picks the measured count up where its predecessor handed over."""

import json
import time
from dataclasses import asdict
from datetime import timedelta
from pathlib import Path

import pytest
from django.utils import timezone

from teatree.core.admission import measured_runtime
from teatree.core.admission.generation_admission import handover_key
from teatree.core.admission.measured_admission import ADMISSION_STEP, Metric, Sample
from teatree.core.models import ConfigSetting, WorkerGeneration
from tests.teatree_core.test_measured_admission import sample

pytestmark = [pytest.mark.django_db, pytest.mark.real_measured_admission]

PREDECESSOR = "a" * 40
SUCCESSOR = "b" * 40


class FakeSampler:
    """The host reading the runtime takes, with the memory left free set per test."""

    available = 48.2

    def __init__(self, *_args: object, **_kwargs: object) -> None:
        pass

    def read(self, now: float, _previous: tuple[int, int] | None) -> tuple[Sample, tuple[int, int]]:
        return sample(now, available=self.available), (1, 2)


@pytest.fixture
def box(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("T3_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(measured_runtime, "LinuxSampler", FakeSampler)
    monkeypatch.setattr(FakeSampler, "available", 48.2)
    monkeypatch.setattr(measured_runtime, "worktree_root", lambda: tmp_path)
    monkeypatch.setattr(measured_runtime, "_task_evidence", lambda _now: {})
    return tmp_path


def drained(at: float) -> Sample:
    reading = sample(at)
    reading.metrics["tasks.running"] = Metric(0, "Task.live seats", at, "host")
    return reading


def write_state(root: Path, now: float, **fields: object) -> None:
    """The state the drain left: the count fell with the parked tasks, healthy samples in the window."""
    state = {
        "count": 2,
        "hold": False,
        "reason": "headroom",
        "decided_at": now - 30,
        "changed_at": now - 400,
        "samples": [asdict(drained(now - 60 * step)) for step in range(10, 0, -1)],
        **fields,
    }
    (root / "admission-measurements.json").write_text(json.dumps(state))


def successor_took_over(monkeypatch: pytest.MonkeyPatch, *, seats: int) -> None:
    WorkerGeneration.objects.boot(PREDECESSOR)
    ConfigSetting.objects.set_value(
        handover_key(SUCCESSOR), {"current": PREDECESSOR, "migrations": [], "tasks": list(range(1, seats + 1))}
    )
    WorkerGeneration.objects.register(SUCCESSOR)
    WorkerGeneration.objects.hand_over(SUCCESSOR)
    monkeypatch.setenv("FACTORY_GENERATION", SUCCESSOR)


class TestAdmissionInheritsTheHandover:
    def test_a_successor_returns_to_the_seats_its_predecessor_handed_over(
        self, box: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        successor_took_over(monkeypatch, seats=5)
        now = time.time() + 1
        write_state(box, now)

        decision = measured_runtime._read_locked(box, now, 0, 12)

        assert (decision.count, decision.reason, decision.hold) == (5 + ADMISSION_STEP, "headroom", False)
        assert json.loads((box / "admission-measurements.json").read_text())["count"] == 5 + ADMISSION_STEP

    def test_an_inherited_count_never_overrides_a_crossed_peril_line(
        self, box: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        successor_took_over(monkeypatch, seats=5)
        monkeypatch.setattr(FakeSampler, "available", 2.0)
        now = time.time() + 1
        write_state(box, now)

        decision = measured_runtime._read_locked(box, now, 0, 12)

        assert decision.reason == "peril: memory.available"
        assert decision.count == 0
        assert decision.hold

    def test_a_peril_after_the_takeover_ends_the_inheritance(self, box: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        successor_took_over(monkeypatch, seats=5)
        now = time.time() + 1
        write_state(box, now, peril_at=now - 0.5)

        assert measured_runtime._read_locked(box, now, 0, 12).count == ADMISSION_STEP + 1

    def test_the_inheritance_lasts_one_window_after_activation(
        self, box: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        successor_took_over(monkeypatch, seats=5)
        WorkerGeneration.objects.filter(sha=SUCCESSOR).update(activated_at=timezone.now() - timedelta(minutes=21))
        now = time.time()
        write_state(box, now)

        assert measured_runtime._read_locked(box, now, 0, 12).count == ADMISSION_STEP + 1

    def test_a_draining_generation_reads_the_count_and_never_writes_it(
        self, box: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        WorkerGeneration.objects.boot(PREDECESSOR).begin_drain(deadline=timezone.now() + timedelta(minutes=30))
        monkeypatch.setenv("FACTORY_GENERATION", PREDECESSOR)
        now = time.time()
        write_state(box, now, count=7)
        before = (box / "admission-measurements.json").read_text()

        decision = measured_runtime._read_locked(box, now, 0, 12)

        assert decision.count == 7
        assert (box / "admission-measurements.json").read_text() == before

    def test_a_worker_without_a_handover_ramps_from_the_running_tasks(self, box: Path) -> None:
        now = time.time()
        write_state(box, now)

        assert measured_runtime._read_locked(box, now, 0, 12).count == ADMISSION_STEP + 1
