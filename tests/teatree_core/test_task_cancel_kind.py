import contextlib
import io

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.core.models import Session, Task, TaskAttempt, Ticket
from teatree.core.models.task_cancel_source import (
    CancelWithoutReasonError,
    cancel_kind,
    cancel_said_stop,
    record_cancel,
    replaced_by,
    settled_by_its_cancel,
)


class TestACancelSaysWhatItMeans(TestCase):
    def setUp(self) -> None:
        ticket = Ticket.objects.create(overlay="test")
        session = Session.objects.create(ticket=ticket, agent_id="coding")
        self.task = Task.objects.create(ticket=ticket, session=session, phase="coding")
        other = Ticket.objects.create(overlay="test")
        self.successor = Task.objects.create(
            ticket=other, session=Session.objects.create(ticket=other, agent_id="coding"), phase="coding"
        )

    def _cancel(self, **options: object) -> str:
        err = io.StringIO()
        with contextlib.suppress(SystemExit):
            call_command("tasks", "cancel", self.task.pk, stderr=err, **{"reason": "not wanted", **options})
        self.task.refresh_from_db()
        return err.getvalue()

    def test_a_cancel_that_says_neither_is_refused_and_cancels_nothing(self) -> None:
        refusal = self._cancel()

        assert "--stop" in refusal
        assert "--replaced-by" in refusal
        assert self.task.status == Task.Status.PENDING

    def test_a_cancel_that_says_both_is_refused(self) -> None:
        self._cancel(stop=True, replaced_by=self.successor.pk)

        assert self.task.status == Task.Status.PENDING

    def test_stop_is_recorded_on_the_attempt(self) -> None:
        self._cancel(stop=True)

        assert self.task.status == Task.Status.FAILED
        assert cancel_kind(self.task) == "stop"
        assert replaced_by(self.task) is None

    def test_the_successor_is_recorded_on_the_attempt(self) -> None:
        self._cancel(replaced_by=self.successor.pk)

        assert cancel_kind(self.task) == "replaced_by"
        assert replaced_by(self.task) == self.successor.pk
        assert f"task {self.successor.pk} replaces it" in settled_by_its_cancel(self.task)

    def test_only_a_cancel_that_said_what_it_meant_settles_its_task(self) -> None:
        assert (cancel_said_stop(self.task), settled_by_its_cancel(self.task)) == (False, "")

        self._cancel(stop=True)

        assert cancel_said_stop(self.task)
        assert settled_by_its_cancel(self.task).endswith("the work stops, so nothing is carried on")

    def test_a_cancel_recorded_before_cancels_carried_a_kind_said_nothing(self) -> None:
        TaskAttempt.objects.create(task=self.task, exit_code=1, result={"cancel_source": "owner"})

        assert (cancel_said_stop(self.task), settled_by_its_cancel(self.task)) == (False, "")

    def test_a_successor_that_does_not_exist_is_refused(self) -> None:
        assert "not found" in self._cancel(replaced_by=self.successor.pk + 100)
        assert self.task.status == Task.Status.PENDING

    def test_a_cancel_with_no_successor_records_a_stop(self) -> None:
        record_cancel(self.task, "the owner said stop", source="owner")

        assert cancel_kind(self.task) == "stop"
        assert TaskAttempt.objects.filter(task=self.task).count() == 1

    def test_a_cancel_from_any_source_without_a_reason_is_refused(self) -> None:
        with pytest.raises(CancelWithoutReasonError):
            record_cancel(self.task, "  ", source="coordinator")

        self.task.refresh_from_db()
        assert self.task.status == Task.Status.PENDING
        assert not TaskAttempt.objects.filter(task=self.task).exists()
