"""A browser spec the testing slot could not run is the e2e phase's to run, on a ticket whose change shows."""

from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.models import Session, Task, TaskAttempt, Ticket
from teatree.core.models.task_testing_gate import advance_tested_ticket
from tests._published_e2e_requests import serving_e2e_requests
from tests.factories import planned_ticket
from tests.teatree_core.test_e2e_phase_route import VISIBLE
from tests.teatree_core.test_e2e_phase_route import _ticket as changed_ticket

_SPEC = "e2e/specs/order.spec.ts"
_UNIT = {"name": "nx test web", "command": "npx nx test web", "passed": True}
_NOT_RUN = {
    "name": _SPEC,
    "command": f"npx playwright test {_SPEC}",
    "passed": False,
    "failure_kind": "capability_missing",
}


def _testing_task(ticket: Ticket, tests_run: list[dict[str, object]]) -> Task:
    session = Session.objects.create(ticket=ticket, agent_id="testing")
    task = Task.objects.create(ticket=ticket, session=session, phase="testing", status=Task.Status.COMPLETED)
    TaskAttempt.objects.create(task=task, exit_code=0, result={"tests_run": tests_run})
    return task


class TestASpecTheSlotCouldNotRun(TestCase):
    def setUp(self) -> None:
        self.ticket = planned_ticket(overlay="test", role=Ticket.Role.AUTHOR, state=Ticket.State.CODED)

    def _advance(self, tests_run: list[dict[str, object]], *, shows: bool = True) -> bool:
        task = _testing_task(self.ticket, tests_run)
        with (
            patch("teatree.core.models.task_testing_gate.change_needs_e2e", return_value=shows),
            patch("teatree.core.models.ticket_e2e_route.change_needs_e2e", return_value=shows),
        ):
            advanced = advance_tested_ticket(task, self.ticket)
        self.ticket.refresh_from_db()
        return advanced

    def test_with_no_merge_request_yet_it_goes_to_the_self_review_and_the_e2e_follows_the_merge_request(self) -> None:
        advanced = self._advance([_UNIT, _NOT_RUN])

        assert advanced is True
        assert self.ticket.state == Ticket.State.TESTED
        assert not Task.objects.filter(ticket=self.ticket, phase="e2e").exists()
        assert Task.objects.filter(ticket=self.ticket, phase="reviewing", status=Task.Status.PENDING).exists()

    def test_it_still_holds_a_ticket_whose_change_does_not_show(self) -> None:
        advanced = self._advance([_UNIT, _NOT_RUN], shows=False)

        assert advanced is False
        assert self.ticket.state == Ticket.State.CODED
        assert Task.objects.filter(ticket=self.ticket, phase="testing").count() == 1

    def test_it_is_no_substitute_for_a_passing_run(self) -> None:
        advanced = self._advance([_NOT_RUN])

        assert advanced is False
        assert self.ticket.state == Ticket.State.CODED

    def test_a_failing_spec_that_ran_still_holds_the_ticket(self) -> None:
        ran_and_failed = {**_NOT_RUN, "failure_kind": "assertion"}

        assert self._advance([_UNIT, ran_and_failed]) is False
        assert self.ticket.state == Ticket.State.CODED

    def test_another_failing_run_beside_a_deferred_spec_still_holds_the_ticket(self) -> None:
        failing_unit = {"name": "nx test shared", "command": "npx nx test shared", "passed": False}

        assert self._advance([_UNIT, _NOT_RUN, failing_unit]) is False
        assert self.ticket.state == Ticket.State.CODED

    def test_a_clean_round_leaves_no_deferred_names_behind(self) -> None:
        self._advance([_UNIT, _NOT_RUN])
        self.ticket.state = Ticket.State.CODED
        self.ticket.save()

        self._advance([_UNIT])

        assert "e2e_deferred_specs" not in self.ticket.extra


class TestASpecTheSlotCouldNotRunOnAnOpenRequest(TestCase):
    @pytest.fixture(autouse=True)
    def _published_request(self, tmp_path: Path, e2e_scene: object) -> Iterator[None]:
        with serving_e2e_requests():
            self.ticket, _forge = changed_ticket(tmp_path, changed=VISIBLE)
            yield

    def test_it_does_not_hold_a_ticket_whose_change_shows_and_the_e2e_task_names_it(self) -> None:
        task = _testing_task(self.ticket, [_UNIT, _NOT_RUN])
        with patch("teatree.core.models.task_testing_gate.change_needs_e2e", return_value=True):
            advanced = advance_tested_ticket(task, self.ticket)
        self.ticket.refresh_from_db()

        e2e = Task.objects.get(ticket=self.ticket, phase="e2e")
        assert advanced is True
        assert self.ticket.state == Ticket.State.TESTED
        assert _SPEC in e2e.execution_reason
        assert not Task.objects.filter(ticket=self.ticket, phase="testing", status=Task.Status.PENDING).exists()
