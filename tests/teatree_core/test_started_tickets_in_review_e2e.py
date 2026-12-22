"""An open merge request that still owes its e2e run is recovered by the sweep, not read as waiting on a person."""

from pathlib import Path

import pytest
from django.test import TestCase

from teatree.core.models import Task, TaskAttempt, Ticket
from tests._published_e2e_requests import published_e2e_requests
from tests._stranded_fixtures import record_green_e2e_run
from tests.teatree_core.test_e2e_bypass_honoured_at_every_call_site import MR_URL, NOTE, VISIBLE, _bypass
from tests.teatree_core.test_started_tickets_tested_branch import _open, _tasks, _tested
from tests.teatree_started_tickets.test_started_tickets import _failed, _outcome_of

pytestmark = pytest.mark.usefixtures("e2e_scene", published_e2e_requests.__name__)

_STAYS = (
    "the checkout {path} stays at 2a2a2a2a2a2a while the open merge request "
    f"{MR_URL} is at 1a1a1a1a1a1a: it holds uncommitted changes"
)


def _opened(root: Path) -> tuple[Ticket, str]:
    ticket, forge = _tested(root, changed=VISIBLE)
    Ticket.objects.filter(pk=ticket.pk).update(state=Ticket.State.PR_OPENED)
    ticket.refresh_from_db()
    return ticket, forge.head


def _crashed_e2e(ticket: Ticket, root: Path) -> Task:
    task = _failed(ticket, "e2e", error=_STAYS.format(path=root), hours_ago=3)
    TaskAttempt.objects.filter(task=task).update(outcome=TaskAttempt.Outcome.CRASH)
    return task


class TestACrashedE2eOnAnOpenMergeRequest(TestCase):
    @pytest.fixture(autouse=True)
    def _inject_tmp_path(self, tmp_path: Path) -> None:
        self._root = tmp_path / "checkout"

    def test_the_sweep_runs_the_e2e_again_at_the_head_instead_of_waiting_on_the_merge_request(self) -> None:
        ticket, head = _opened(self._root)
        _crashed_e2e(ticket, self._root)

        outcome = _outcome_of(ticket)

        ticket.refresh_from_db()
        assert outcome.action.startswith("scheduled e2e task"), outcome
        assert ticket.state == Ticket.State.PR_OPENED
        assert _open(ticket) == ["e2e"]
        assert f"head {head[:12]}" in _tasks(ticket, "e2e")[-1].execution_reason

    def test_a_crash_of_that_run_at_the_same_head_climbs_the_halt_ladder_instead_of_looping(self) -> None:
        ticket, _head = _opened(self._root)
        _crashed_e2e(ticket, self._root)
        _outcome_of(ticket)
        [rerun] = ticket.tasks.filter(status=Task.Status.PENDING)
        TaskAttempt.objects.create(task=rerun, exit_code=1, error=_STAYS.format(path=self._root))
        Task.objects.filter(pk=rerun.pk).update(status=Task.Status.FAILED)

        outcome = _outcome_of(ticket)

        assert outcome.kind == "halted", outcome
        assert not ticket.tasks.filter(phase="e2e", status__in=Task.Status.active()).exists()

    def _assert_still_waits_on_its_review(self, ticket: Ticket) -> None:
        outcome = _outcome_of(ticket)

        assert outcome.kind == "waiting", outcome
        assert _tasks(ticket, "e2e") == []

    def test_a_merge_request_whose_head_has_a_published_green_e2e_run_still_waits_on_its_review(self) -> None:
        ticket, head = _opened(self._root)
        record_green_e2e_run(ticket, head, note=NOTE)

        self._assert_still_waits_on_its_review(ticket)

    def test_a_merge_request_whose_head_has_a_bypass_still_waits_on_its_review(self) -> None:
        ticket, head = _opened(self._root)
        _bypass(ticket, head)

        self._assert_still_waits_on_its_review(ticket)
