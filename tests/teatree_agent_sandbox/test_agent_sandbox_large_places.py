"""Large phases request the template's resources and compete for the same measured capacity."""

from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest
from django.test import TestCase
from django.utils import timezone

from teatree.agent_sandbox import demand, dispatch
from teatree.agent_sandbox.job_placement import (
    LARGE_CPU_ANNOTATION,
    LARGE_MEMORY_ANNOTATION,
    LARGE_STORAGE_ANNOTATION,
    LEASE_LABEL,
    LEASE_OWNER_ANNOTATION,
    RUN_LABEL,
    STORAGE,
)
from teatree.agent_sandbox.placement import LARGE_SEAT_NUMBER, LEASE_PREFIX, CaptureLimits, RunRefusedError, SeatPool
from teatree.core.modelkit.phases import E2E_PHASE
from teatree.core.models import LoopLease, Session, Task, Ticket
from tests._agent_sandbox_job_kit import FakeCluster, running_pods
from tests._control_plane import enter_control_plane, measured_places

LARGE_PLACE = f"{LEASE_PREFIX}{LARGE_SEAT_NUMBER}1"
SIZE = {LARGE_CPU_ANNOTATION: "2", LARGE_MEMORY_ANNOTATION: "12Gi", LARGE_STORAGE_ANNOTATION: "30Gi"}
TEMPLATE_RESOURCES = {"requests": {"cpu": "500m", "memory": "1Gi", STORAGE: "2Gi"}, "limits": {STORAGE: "10Gi"}}
LARGE_RESOURCES = {
    "requests": {"cpu": "2", "memory": "12Gi", STORAGE: "2Gi"},
    "limits": {"memory": "12Gi", STORAGE: "30Gi"},
}
PRINT_DONE = ["python", "import sys; print('built'); sys.exit(0)"]
LIMITS = CaptureLimits(wait_seconds=5.0)


def _claimed(phase: str, number: int) -> Task:
    ticket = Ticket.objects.create(overlay="t3-teatree", issue_url=f"https://example.test/work_items/{number}")
    task = Task.objects.create(
        ticket=ticket, session=Session.objects.create(ticket=ticket, agent_id=phase), phase=phase
    )
    Task.objects.filter(pk=task.pk).update(
        status=Task.Status.CLAIMED, lease_expires_at=timezone.now() + timedelta(hours=1)
    )
    return task


def _promised(task: Task) -> bool:
    owner = f"{dispatch.TASK_OWNER}{task.pk}"
    return dispatch.SlotSeats.promise(owner, lease_seconds=600, pool=dispatch.SlotSeats.pool_of(task))


@pytest.mark.django_db
class TestMeasuredLargeRuns:
    @pytest.mark.parametrize("first_phase", ["coding", E2E_PHASE])
    def test_a_measured_place_can_go_to_either_size_but_only_once(
        self, first_phase: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        enter_control_plane(monkeypatch)
        measured_places(monkeypatch, 1)
        monkeypatch.setenv(demand.LARGE_PHASES_SETTING, E2E_PHASE)
        first = _claimed(first_phase, 1)
        assert _promised(first)
        assert not dispatch.SlotSeats.has_room(SeatPool.LARGE)
        assert not dispatch.SlotSeats.has_room()
        assert not _promised(_claimed("coding", 2))
        assert not _promised(_claimed(E2E_PHASE, 3))
        assert LoopLease.objects.filter(name=LARGE_PLACE, owner=f"{dispatch.TASK_OWNER}{first.pk}").exists() == (
            first_phase == E2E_PHASE
        )

    def test_two_large_runs_can_use_two_measured_places(self, monkeypatch: pytest.MonkeyPatch) -> None:
        enter_control_plane(monkeypatch)
        measured_places(monkeypatch, 2)
        monkeypatch.setenv(demand.LARGE_PHASES_SETTING, E2E_PHASE)
        assert _promised(_claimed(E2E_PHASE, 1))
        assert _promised(_claimed(E2E_PHASE, 2))
        assert not _promised(_claimed(E2E_PHASE, 3))


@pytest.mark.parametrize(
    ("cluster", "phases", "phase", "pool"),
    [
        (True, None, E2E_PHASE, SeatPool.RUNS),
        (True, "", E2E_PHASE, SeatPool.RUNS),
        (True, "e2e", E2E_PHASE, SeatPool.LARGE),
        (True, " e2e, testing ", "testing", SeatPool.LARGE),
        (True, "e2e", "coding", SeatPool.RUNS),
        (True, "e2e", None, SeatPool.RUNS),
        (False, "e2e", E2E_PHASE, SeatPool.RUNS),
    ],
)
def test_the_named_phases_choose_the_pod_size(
    *, cluster: bool, phases: str | None, phase: str | None, pool: SeatPool, monkeypatch: pytest.MonkeyPatch
) -> None:
    if cluster:
        enter_control_plane(monkeypatch)
    if phases is not None:
        monkeypatch.setenv(demand.LARGE_PHASES_SETTING, phases)
    else:
        monkeypatch.delenv(demand.LARGE_PHASES_SETTING, raising=False)
    assert SeatPool.of_phase(phase) is pool


@pytest.fixture
def cluster(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[FakeCluster]:
    with running_pods(tmp_path, monkeypatch) as fake:
        monkeypatch.setenv(demand.LARGE_PHASES_SETTING, E2E_PHASE)
        yield fake


class TestALargeRunsPod(TestCase):
    @pytest.fixture(autouse=True)
    def _cluster(self, cluster: FakeCluster) -> None:
        self.cluster = cluster

    def _capture_on(self, pool: SeatPool) -> tuple[int, str]:
        with dispatch.SlotSeats.held("hold:build", lease_seconds=600, pool=pool):
            return dispatch.SlotSeats.capture(PRINT_DONE, cwd=self.cluster.slot.cwd, limits=LIMITS)

    def _containers(self) -> list[dict]:
        [job] = self.cluster.jobs.values()
        return job["spec"]["template"]["spec"]["containers"]

    def _sized_template(self) -> None:
        self.cluster.annotations = dict(SIZE)
        for container in self.cluster.template["spec"]["containers"]:
            container["resources"] = TEMPLATE_RESOURCES

    def test_a_run_on_a_large_place_asks_for_the_size_the_template_declares(self) -> None:
        self._sized_template()

        assert self._capture_on(SeatPool.LARGE) == (0, "built\n")
        [job] = self.cluster.jobs.values()
        assert job["metadata"]["labels"][LEASE_LABEL] == f"{LARGE_SEAT_NUMBER}1"
        assert [container["resources"] for container in self._containers()] == [LARGE_RESOURCES]

    def test_a_template_that_declares_no_large_size_refuses_the_run_and_starts_no_job(self) -> None:
        with pytest.raises(RunRefusedError, match=LARGE_MEMORY_ANNOTATION):
            self._capture_on(SeatPool.LARGE)

        assert self.cluster.jobs == {}

    def test_a_template_that_declares_no_large_disk_limit_refuses_the_run(self) -> None:
        self._sized_template()
        del self.cluster.annotations[LARGE_STORAGE_ANNOTATION]

        with pytest.raises(RunRefusedError, match=LARGE_STORAGE_ANNOTATION):
            self._capture_on(SeatPool.LARGE)

        assert self.cluster.jobs == {}

    def test_a_template_whose_run_asks_for_no_disk_refuses_a_large_run(self) -> None:
        self.cluster.annotations = dict(SIZE)

        with pytest.raises(RunRefusedError, match=f"{STORAGE} request"):
            self._capture_on(SeatPool.LARGE)

        assert self.cluster.jobs == {}

    def test_a_run_on_an_ordinary_seat_keeps_the_templates_own_resources(self) -> None:
        self.cluster.annotations = dict(SIZE)

        assert self._capture_on(SeatPool.RUNS) == (0, "built\n")
        assert ["resources" in container for container in self._containers()] == [False]

    def test_the_claim_keeps_a_running_job_on_a_large_place(self) -> None:
        e2e = _claimed(E2E_PHASE, 1)
        owner = f"{dispatch.TASK_OWNER}{e2e.pk}"
        assert _promised(e2e)
        self.cluster.jobs["agent-run-5-e2e"] = {
            "metadata": {
                "name": "agent-run-5-e2e",
                "labels": {RUN_LABEL: "true", LEASE_LABEL: f"{LARGE_SEAT_NUMBER}1"},
                "annotations": {LEASE_OWNER_ANNOTATION: owner},
            }
        }

        dispatch.SlotSeats.gate()

        assert self.cluster.deleted == []
