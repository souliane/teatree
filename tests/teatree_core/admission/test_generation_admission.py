"""``teatree.core.admission.generation_admission`` — the claim verdict and the stranded-drain heal."""

from collections.abc import Generator
from contextlib import contextmanager
from datetime import timedelta
from functools import partial
from unittest.mock import patch

import pytest
from django.db import DatabaseError, ProgrammingError
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from teatree.core.managers_task_claim import claim_admission_block_reason, claim_when_admitted
from teatree.core.models import Session, Task, Ticket, WorkerGeneration
from tests._db_failure import database_failure
from tests.teatree_core._generation_registry import generation_database_error, missing_generation_registry

_N = "a" * 40
_N1 = "b" * 40


@contextmanager
def _running_as(sha: str) -> Generator[None]:
    with patch.dict("os.environ", {"FACTORY_GENERATION": sha}):
        yield


class TestADrainStrandedPastItsDeadlineReopens(TestCase):
    def setUp(self) -> None:
        ticket = Ticket.objects.create(overlay="test")
        self.task = Task.objects.create(
            ticket=ticket, session=Session.objects.create(ticket=ticket, overlay="test"), phase="coding"
        )
        WorkerGeneration.objects.boot(_N).begin_drain(deadline=timezone.now() - timedelta(seconds=1))

    def test_a_worker_whose_drain_expired_with_no_successor_claims_again(self) -> None:
        with _running_as(_N):
            assert Task.objects.claim_next_pending(claimed_by="worker-1") == self.task

        assert WorkerGeneration.objects.state_of(_N) == WorkerGeneration.State.ACTIVE

    def test_a_single_task_claim_heals_through_the_claim_window(self) -> None:
        with _running_as(_N):
            refusal = claim_when_admitted(partial(self.task.claim, claimed_by="worker-1"))

        assert refusal == ""
        self.task.refresh_from_db()
        assert self.task.status == Task.Status.CLAIMED
        assert WorkerGeneration.objects.state_of(_N) == WorkerGeneration.State.ACTIVE

    def test_a_heal_is_seen_by_the_very_next_admission_check(self) -> None:
        with _running_as(_N):
            assert claim_admission_block_reason() == "this worker's generation aaaaaaaaaaaa is draining"

            assert Task.objects.claim_next_pending(claimed_by="worker-1") == self.task

    def test_the_admission_read_reports_and_writes_nothing(self) -> None:
        with _running_as(_N):
            assert claim_admission_block_reason() == "this worker's generation aaaaaaaaaaaa is draining"

        assert WorkerGeneration.objects.state_of(_N) == WorkerGeneration.State.DRAINING

    def test_a_successor_still_starting_keeps_it_closed(self) -> None:
        WorkerGeneration.objects.register(_N1)

        with _running_as(_N):
            assert claim_admission_block_reason() == "this worker's generation aaaaaaaaaaaa is draining"


class TestGenerationAdmissionWithoutTheRegistry(TransactionTestCase):
    """The unmigrated registry is read in autocommit, as at boot: inside a transaction the server aborts it."""

    def _pending_task(self) -> Task:
        ticket = Ticket.objects.create(overlay="test")
        return Task.objects.create(
            ticket=ticket, session=Session.objects.create(ticket=ticket, overlay="test"), phase="coding"
        )

    def test_a_missing_registry_reports_unregistered_and_admits(self) -> None:
        with (
            _running_as(_N),
            missing_generation_registry(),
            self.assertLogs("teatree.core.admission.generation_admission", level="WARNING") as messages,
        ):
            assert claim_admission_block_reason() == ""

        assert any("unregistered" in message.lower() and _N[:12] in message for message in messages.output)

    def test_a_missing_registry_does_not_block_the_public_claim(self) -> None:
        task = self._pending_task()
        with _running_as(_N), missing_generation_registry():
            claimed = Task.objects.claim_next_pending(claimed_by="worker-1")

        assert claimed is not None
        assert claimed.pk == task.pk
        task.refresh_from_db()
        assert task.status == Task.Status.CLAIMED
        assert task.claimed_generation == _N

    def _assert_errors_surface_before_admission_or_claim(self, error: DatabaseError) -> None:
        task = self._pending_task()
        with _running_as(_N):
            operations = [
                claim_admission_block_reason,
                partial(Task.objects.claim_next_pending, claimed_by="worker-1"),
            ]
            for operation in operations:
                with (
                    self.subTest(operation=operation),
                    generation_database_error(error),
                    pytest.raises(DatabaseError) as raised,
                ):
                    operation()
                assert raised.value is error

        task.refresh_from_db()
        assert task.status == Task.Status.PENDING
        assert not WorkerGeneration.objects.exists()

    def test_a_locked_database_is_never_an_admission_pass(self) -> None:
        self._assert_errors_surface_before_admission_or_claim(database_failure())

    def test_a_broken_database_is_never_an_admission_pass(self) -> None:
        self._assert_errors_surface_before_admission_or_claim(DatabaseError("disk I/O error"))

    def test_an_unrelated_missing_table_is_not_an_admission_pass(self) -> None:
        self._assert_errors_surface_before_admission_or_claim(
            ProgrammingError('relation "unrelated_table" does not exist')
        )

    def test_a_missing_column_is_not_an_admission_pass(self) -> None:
        self._assert_errors_surface_before_admission_or_claim(
            ProgrammingError('column "missing" of relation "teatree_worker_generation" does not exist')
        )

    def test_a_permission_error_is_not_an_admission_pass(self) -> None:
        self._assert_errors_surface_before_admission_or_claim(
            ProgrammingError('permission denied for relation "teatree_worker_generation"')
        )
