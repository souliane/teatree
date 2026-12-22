import fcntl
import json
from pathlib import Path

import pytest
from django.utils import timezone

from teatree.core.admission.measured_admission import EMERGENCY_SEAT_CAP
from teatree.core.admission.measured_runtime import capacity_inputs, recorded_count
from teatree.core.agent_admission import headless_admission_status
from teatree.core.overlay_loader import get_all_overlays
from teatree.deploy_roles import ROLE_SETTING, Role
from teatree.seam_default.credentials import FACTORY_OVERLAY
from tests.teatree_seam_default.test_headless_admission_runtime import measured_host as measured_host_fixture
from tests.teatree_seam_default.test_headless_admission_runtime import seed, tasks

pytestmark = [pytest.mark.django_db, pytest.mark.real_measured_admission]

measured_host = measured_host_fixture


def _worker_decided(root: Path, *, count: int) -> None:
    seed(root)
    path = root / "admission-measurements.json"
    decided = {"count": count, "reason": "headroom", "hold": False, "decided_at": timezone.now().timestamp()}
    path.write_text(json.dumps({**json.loads(path.read_text()), **decided, "inputs": {}}))


class TestHookHeadlessAdmission:
    def test_a_worker_without_any_run_counts_can_grow_from_its_measured_history(
        self, measured_host: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("FACTORY_AGENT_MAX_RUNS", raising=False)
        seed(measured_host)
        tasks(3)
        decision = headless_admission_status().capacity
        assert decision.count > 1
        assert decision.reason != "slots-unavailable"

    def test_a_pod_per_run_needs_no_installed_slot_limit(
        self, measured_host: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert callable(get_all_overlays()[FACTORY_OVERLAY].admission_capacity)
        monkeypatch.setenv("FACTORY_AGENT_MAX_RUNS", "1")
        monkeypatch.setenv("FACTORY_LARGE_MAX_RUNS", "9")
        assert capacity_inputs() == EMERGENCY_SEAT_CAP

    def test_no_slots_never_means_unbounded(self, measured_host: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(ROLE_SETTING, Role.ADMIN.value)
        seed(measured_host)
        status = headless_admission_status()
        assert status.capacity.bound == 1  # one nominal seat, never unbounded
        assert status.capacity.count == 1
        assert status.capacity.hold
        assert status.capacity.reason == "slots-unavailable"

    def test_a_process_without_slots_admits_against_the_count_the_worker_decided(
        self, measured_host: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(ROLE_SETTING, Role.ADMIN.value)
        _worker_decided(measured_host, count=9)
        tasks(3)

        status = headless_admission_status()

        assert (status.capacity.count, status.capacity.reason) == (9, "headroom")
        assert status.verdict().denied_reason("coding") is None
        assert recorded_count() == 9

    def test_a_process_without_slots_reads_the_same_count_while_the_worker_holds_the_measuring_lock(
        self, measured_host: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(ROLE_SETTING, Role.ADMIN.value)
        _worker_decided(measured_host, count=9)

        with (measured_host / "admission-measurements.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            status = headless_admission_status()

        assert status.capacity.count == 9
