"""The worker supervisor resumes its own generation when a drain outlives its deadline with no successor."""

from datetime import timedelta
from itertools import count
from typing import Any
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from teatree.core.admission.generation_admission import generation_admission_refusal, reopen_own_stranded_drain
from teatree.core.models import WorkerGeneration
from teatree.loops.enable_verdict import FleetAdmission
from teatree.loops.worker import LoopWorker, WorkerSeams

_N = "a" * 40
_N1 = "b" * 40


def _noop(*_args: object, **_kwargs: object) -> None:
    return None


def _worker(*, polls: int, **overrides: Any) -> LoopWorker:
    """A worker with no executors that supervises for exactly *polls* polls, then stops cleanly."""
    holder: list[LoopWorker] = []
    slept = count(1)

    def sleep(_seconds: float) -> None:
        if next(slept) >= polls:
            holder[0].request_stop()

    seams: dict[str, Any] = {
        "read_admission": lambda: FleetAdmission.NONE,
        "read_pressure": lambda: None,
        "reconcile": _noop,
        "seed_chains": _noop,
        "expire": _noop,
        "kill_ticks": _noop,
        "reclaim_leases": _noop,
        "keep_coordinator": _noop,
        "reap_leases": _noop,
        "claim_master": _noop,
        "release_master": _noop,
        "start_live_ingress": _noop,
        "publish_health": _noop,
        "sleep": sleep,
        "poll_seconds": 0.0,
        "loops_executors": 1,
        "read_agent_queues": lambda: (),
    }
    holder.append(LoopWorker(WorkerSeams(**(seams | overrides))))
    return holder[0]


def _drain(*, deadline_in: timedelta) -> None:
    WorkerGeneration.objects.boot(_N).begin_drain(deadline=timezone.now() + deadline_in)


class TestTheSupervisorResumesAStrandedDrain(TestCase):
    def test_a_drain_past_its_deadline_with_no_successor_admits_again_after_one_poll(self) -> None:
        _drain(deadline_in=-timedelta(seconds=1))

        with patch.dict("os.environ", {"FACTORY_GENERATION": _N}):
            assert generation_admission_refusal() == "this worker's generation aaaaaaaaaaaa is draining"

            _worker(polls=1).run()

            assert generation_admission_refusal() == ""
        assert WorkerGeneration.objects.state_of(_N) == WorkerGeneration.State.ACTIVE

    def test_a_drain_inside_its_deadline_stays_closed(self) -> None:
        _drain(deadline_in=timedelta(minutes=30))

        with patch.dict("os.environ", {"FACTORY_GENERATION": _N}):
            _worker(polls=2).run()

        assert WorkerGeneration.objects.state_of(_N) == WorkerGeneration.State.DRAINING

    def test_a_serving_successor_keeps_the_drained_generation_closed(self) -> None:
        _drain(deadline_in=-timedelta(seconds=1))
        WorkerGeneration.objects.boot(_N1)

        with patch.dict("os.environ", {"FACTORY_GENERATION": _N}):
            _worker(polls=2).run()

        assert WorkerGeneration.objects.state_of(_N) == WorkerGeneration.State.DRAINING
        assert WorkerGeneration.objects.state_of(_N1) == WorkerGeneration.State.ACTIVE


class TestTheResumeSeam:
    def test_every_poll_asks(self) -> None:
        asked: list[int] = []

        _worker(polls=3, reopen_drain=lambda: asked.append(1)).run()

        assert len(asked) == 3

    def test_a_failing_resume_never_crashes_the_supervisor(self) -> None:
        def boom() -> None:
            raise RuntimeError("control DB locked")

        _worker(polls=2, reopen_drain=boom).run()

    def test_the_default_is_the_generation_heal(self) -> None:
        assert WorkerSeams().reopen_drain is reopen_own_stranded_drain
