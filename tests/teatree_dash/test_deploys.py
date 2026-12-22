"""The health page says, for each recent deploy, how long the drained generation took no new work and the runs cut."""
# test-path: cross-cutting — a dashboard page read through the HTTP client; its imports are the core rows it seeds.

import re
from datetime import timedelta

import pytest
from django.db.models import F
from django.urls import reverse
from django.utils import timezone

from teatree.agents.runner_interruption import _record_checkpoint
from teatree.core.models import Session, Task, TaskAttempt, Ticket, WorkerGeneration
from teatree.generation import GENERATION_ENV, short_sha
from tests.teatree_dash.staff_testcase import StaffDashboardTestCase as TestCase

SHA_N = "1" * 40
SHA_NEXT = "2" * 40
_QUIESCING = "checkpoint: this worker is quiescing for a rolling deploy"


def _row(body: str, generation: str) -> str:
    match = re.search(rf'<tr data-deploy="{generation}">(.*?)</tr>', body, re.DOTALL)
    assert match is not None, generation
    return " ".join(re.sub(r"<[^>]+>", " ", match[1]).split())


class TestTheHealthPageListsWhatEachDeployCut(TestCase):
    @pytest.fixture(autouse=True)
    def _environment(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.environment = monkeypatch

    @staticmethod
    def _claimed(worker: str) -> Task:
        ticket = Ticket.objects.create(overlay="t3-teatree")
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")
        task.claim(claimed_by=worker, claimed_by_session=f"run-{worker}", lease_seconds=900)
        return task

    def test_each_drain_shows_how_long_its_generation_took_no_new_work_and_the_runs_it_cut(self) -> None:
        self.environment.setenv(GENERATION_ENV, SHA_N)
        WorkerGeneration.objects.boot(SHA_N)
        running = [self._claimed(f"worker-{number}") for number in range(3)]
        before_the_drain = _record_checkpoint(running[0], checkpoint=_QUIESCING, usage=None)
        TaskAttempt.objects.filter(pk=before_the_drain.pk).update(ended_at=timezone.now() - timedelta(hours=3))
        WorkerGeneration.objects.get(sha=SHA_N).begin_drain(deadline=timezone.now() + timedelta(minutes=10))
        for task in running[1:]:
            _record_checkpoint(task, checkpoint=_QUIESCING, usage=None)
        WorkerGeneration.objects.filter(sha=SHA_N).update(
            drain_requested_at=F("drain_requested_at") - timedelta(minutes=25)
        )
        WorkerGeneration.objects.register(SHA_NEXT)
        WorkerGeneration.objects.hand_over(SHA_NEXT)
        self.environment.setenv(GENERATION_ENV, SHA_NEXT)
        WorkerGeneration.objects.get(sha=SHA_NEXT).begin_drain(deadline=timezone.now() + timedelta(minutes=10))

        body = self.client.get(reverse("dash:health")).content.decode()

        assert _row(body, short_sha(SHA_N)).endswith("25 min 2")
        assert _row(body, short_sha(SHA_NEXT)).endswith("0 min, still draining 0")
