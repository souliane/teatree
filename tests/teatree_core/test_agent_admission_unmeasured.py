"""A probe that raises refuses every lane as unmeasured, names its error type, and leaves the held row for the drain."""

import os
import re
from contextlib import AbstractContextManager
from pathlib import Path
from typing import cast
from unittest.mock import patch

from django.db import transaction
from django.test import TestCase

from teatree.core import agent_admission, task_dispatch
from teatree.core.admission.hold import AdmissionHold
from teatree.core.admission.measured_admission import Decision
from teatree.core.admission_hooks import admission_unmeasured
from teatree.core.models import KnownIssue, Session, Task, TaskAttempt, Ticket
from teatree.core.models.task_repair_queries import phase_attempts
from teatree.core.tasks import drain_queue_body
from teatree.dash.selectors import last_failure_by_ticket
from tests.teatree_core.conftest import HEALTHY_QUOTA_SIGNAL

HELD_AS_UNMEASURED = "admission_held: admission unmeasured (probe raised KeyError)"
HEALTH_ROW = "admission_unmeasured:headless"
READABLE_PROBE = Decision(4, "headroom", 4, hold=False, inputs={})
EVERY_LANE = ("coding", "reviewing", "shipping", "answering", "architectural_review", "backlog_sweep", "coordinating")


def _read_capacity_that_raises(running: int) -> Decision:
    raise KeyError(running)


RAISED_AT = f"{Path(__file__).name}:{_read_capacity_that_raises.__code__.co_firstlineno + 1}"


def _probe_raising_key_error() -> AbstractContextManager[object]:
    return patch.object(agent_admission, "read_capacity", _read_capacity_that_raises)


class _ProbeFailureCase(TestCase):
    def setUp(self) -> None:
        for patcher in (
            patch.object(agent_admission, "read_quota_signal", return_value=HEALTHY_QUOTA_SIGNAL),
            patch.object(task_dispatch, "execute_task"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.ticket = Ticket.objects.create()

    def _create(self, phase: str = "coding", ticket: Ticket | None = None) -> Task:
        owner = ticket or self.ticket
        with transaction.atomic():
            return Task.objects.create(ticket=owner, session=Session.objects.create(ticket=owner), phase=phase)


class TestAFailedProbeHoldsNewWorkAsUnmeasured(_ProbeFailureCase):
    def test_a_task_created_in_a_transaction_is_held_as_unmeasured_never_as_a_full_box(self) -> None:
        with _probe_raising_key_error(), self.assertLogs("teatree.core.agent_admission", level="WARNING") as logs:
            task = self._create()

        assert task.attempts.latest("pk").error == HELD_AS_UNMEASURED
        assert not TaskAttempt.objects.filter(error__contains="measured occupancy bound").exists()
        assert not any("measured occupancy bound" in line for line in logs.output)
        assert task_dispatch.execute_task.using.call_count == 0
        task.refresh_from_db()
        assert task.admitted_at is None
        assert last_failure_by_ticket([self.ticket.pk])[self.ticket.pk][0] == HELD_AS_UNMEASURED

    def test_a_real_bound_of_one_names_where_it_came_from_and_which_process_decided_it(self) -> None:
        one_seat = Decision(1, "holding: memory", 1, hold=True, inputs={})
        with patch.object(agent_admission, "read_capacity", return_value=one_seat):
            self._create()
            held = self._create(ticket=Ticket.objects.create())

        reason = held.attempts.latest("pk").error
        source = f"holding: memory, decided by process {os.getpid()}"
        assert reason == f"admission_held: measured occupancy bound reached (1: {source})"
        assert "unmeasured" not in reason

    def test_every_lane_stays_refused_and_the_owner_message_is_held_as_unreadable(self) -> None:
        with _probe_raising_key_error():
            verdict = agent_admission.agent_admission_verdict()
            refusals = {
                phase: (verdict.denied_reason(phase), verdict.claim_denied_reason(phase, seated=True))
                for phase in EVERY_LANE
            }
            hold = task_dispatch.owner_message_hold()

        refused = "admission unmeasured (probe raised KeyError)"
        assert refusals == dict.fromkeys(EVERY_LANE, (refused, refused))
        assert hold is AdmissionHold.UNREADABLE

    def test_no_lane_books_a_seat_on_an_unmeasured_verdict_which_carries_no_shared_bound(self) -> None:
        with _probe_raising_key_error():
            tasks = {phase: self._create(phase) for phase in EVERY_LANE}
        verdict = agent_admission.AgentAdmission.unmeasured(KeyError("pool"))

        admitted = {phase: verdict.admit(task.pk, phase, at="test") for phase, task in tasks.items()}

        assert verdict.shared is None
        assert admitted == dict.fromkeys(EVERY_LANE, False)
        assert not Task.objects.filter(pk__in=[task.pk for task in tasks.values()], admitted_at__isnull=False).exists()

    def test_a_task_held_by_a_failed_probe_is_enqueued_by_the_next_drain_once_the_probe_reads(self) -> None:
        with _probe_raising_key_error():
            task = self._create()

        with patch.object(agent_admission, "read_capacity", return_value=READABLE_PROBE):
            drained = drain_queue_body()

        task.refresh_from_db()
        assert drained["enqueued"] == [task.pk]
        assert task.not_before is None
        assert task.admitted_at is not None
        assert phase_attempts(task) == []


class TestTheHealthRowNamesWhereTheProbeRaised(_ProbeFailureCase):
    def _fail(self, probe: AbstractContextManager[object]) -> None:
        with probe:
            agent_admission.agent_admission_verdict()

    def test_a_probe_failing_in_a_test_double_is_named_by_its_file_and_line(self) -> None:
        self._fail(_probe_raising_key_error())

        row = KnownIssue.objects.get(fingerprint=HEALTH_ROW)
        assert row.severity == KnownIssue.Severity.ERROR
        assert row.summary == f"admission_unmeasured: headless, probe raised KeyError at {RAISED_AT} (1 today)"

    def test_a_probe_failing_inside_the_package_is_named_by_its_package_path(self) -> None:
        malformed = Decision(cast("int", "x"), "headroom", 4, hold=False, inputs={})

        self._fail(patch.object(agent_admission, "read_capacity", return_value=malformed))

        summary = KnownIssue.objects.get(fingerprint=HEALTH_ROW).summary
        assert re.search(r"probe raised TypeError at teatree/core/agent_admission\.py:\d+ \(1 today\)$", summary)

    def test_an_error_that_carries_no_traceback_is_named_by_its_type_alone(self) -> None:
        admission_unmeasured("headless", error=KeyError("pool"))

        summary = KnownIssue.objects.get(fingerprint=HEALTH_ROW).summary
        assert summary == "admission_unmeasured: headless, probe raised KeyError (1 today)"
