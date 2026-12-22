"""A TESTED ticket whose checkout moved on only by test plans is not tested again.

Real git checkouts: the ticket was tested at a head, commits followed, and the retest decision must read the same
history the e2e run matching does. A commit that touches anything outside ``test-plans/``, a tested head the checkout
does not hold or cannot be compared with, and a git that fails all leave the head moved, as before.
"""

from collections.abc import Callable
from pathlib import Path

import pytest
from django_fsm import TransitionNotAllowed, can_proceed

from teatree.core.models import E2eMandatoryRun, Task, Ticket
from teatree.core.models.e2e_mandatory_run import E2eRunEvidence
from teatree.core.models.ticket_retest import TESTED_HEAD_KEY, head_moved_since_testing
from tests._git_forge_fixtures import GitForge
from tests._merge_chain_fixtures import planned_ticket
from tests._published_e2e_requests import published_e2e_requests
from tests.teatree_core.test_e2e_bypass_honoured_at_every_call_site import (
    CLIENT_ISSUE,
    NOTE,
    SPEC,
    VISIBLE,
    _checkout,
    _worktree,
)
from tests.teatree_core.test_started_tickets_tested_branch import _move_head, _open, _tasks, _tested
from tests.teatree_started_tickets.test_started_tickets import _failed, _outcome_of

PLAN = "test-plans/example-client-8986.md"
OLD_PLAN = "test-plans/old.md"


def _tested_ticket(root: Path) -> tuple[Ticket, GitForge]:
    forge = _checkout(root, VISIBLE)
    ticket = planned_ticket(Ticket.State.TESTED)
    ticket.issue_url = CLIENT_ISSUE
    ticket.save()
    ticket.merge_extra(set_keys={TESTED_HEAD_KEY: forge.head})
    _worktree(ticket, "example-client", forge)
    return ticket, forge


def _one_plan_commit(_ticket: Ticket, forge: GitForge) -> None:
    forge.commit({PLAN: "the run passed"}, "record the run in the test plan")


def _several_plan_commits(_ticket: Ticket, forge: GitForge) -> None:
    forge.commit({PLAN: "the run passed"}, "plan one")
    forge.commit({PLAN: "the run passed twice", "test-plans/evidence/a.png": "png"}, "plan two")
    forge.commit({OLD_PLAN: "old"}, "plan three")


def _source_change(_ticket: Ticket, forge: GitForge) -> None:
    forge.commit({VISIBLE: "changed again"}, "change the page")


def _source_change_then_a_plan(_ticket: Ticket, forge: GitForge) -> None:
    forge.commit({VISIBLE: "changed again"}, "change the page")
    forge.commit({PLAN: "the run passed"}, "record the run in the test plan")


def _plan_and_source_in_one_commit(_ticket: Ticket, forge: GitForge) -> None:
    forge.commit({PLAN: "the run passed", VISIBLE: "changed again"}, "plan and page")


def _empty_commit(_ticket: Ticket, forge: GitForge) -> None:
    forge._git("commit", "-q", "--allow-empty", "-m", "sync")


def _tested_head_on_another_line(ticket: Ticket, forge: GitForge) -> None:
    forge.checkout("elsewhere", new=True)
    elsewhere = forge.commit({OLD_PLAN: "old"}, "plan on another line")
    forge.checkout("feature")
    forge.commit({PLAN: "the run passed"}, "record the run in the test plan")
    ticket.merge_extra(set_keys={TESTED_HEAD_KEY: elsewhere})


def _tested_head_the_checkout_does_not_hold(ticket: Ticket, forge: GitForge) -> None:
    forge.commit({PLAN: "the run passed"}, "record the run in the test plan")
    ticket.merge_extra(set_keys={TESTED_HEAD_KEY: "e" * 40})


PLAN_ONLY = [
    pytest.param(_one_plan_commit, id="one-plan-only-commit"),
    pytest.param(_several_plan_commits, id="several-plan-only-commits"),
]
MOVED = [
    pytest.param(_source_change, id="a-source-file-changed"),
    pytest.param(_source_change_then_a_plan, id="a-source-file-changed-then-a-plan"),
    pytest.param(_plan_and_source_in_one_commit, id="a-plan-and-a-source-file-in-one-commit"),
    pytest.param(_empty_commit, id="a-commit-that-touches-no-file"),
    pytest.param(_tested_head_on_another_line, id="a-tested-head-that-is-not-an-ancestor"),
    pytest.param(_tested_head_the_checkout_does_not_hold, id="a-tested-head-the-checkout-does-not-hold"),
]


@pytest.mark.django_db
class TestAPlanOnlyDeltaDoesNotMoveTheTestedHead:
    @pytest.mark.parametrize("move_on", PLAN_ONLY)
    def test_the_head_is_not_moved_and_the_ticket_stays_tested(
        self, tmp_path: Path, move_on: Callable[[Ticket, GitForge], None]
    ) -> None:
        ticket, forge = _tested_ticket(tmp_path / "checkout")

        move_on(ticket, forge)

        assert head_moved_since_testing(ticket) is False
        assert not can_proceed(ticket.retest_after_new_head)
        with pytest.raises(TransitionNotAllowed):
            ticket.retest_after_new_head()
        assert ticket.state == Ticket.State.TESTED
        assert _tasks(ticket, "testing") == []


@pytest.mark.django_db
class TestAnyOtherDeltaStillMovesTheTestedHead:
    @pytest.mark.parametrize("move_on", MOVED)
    def test_the_head_is_moved_and_the_ticket_goes_back_to_coded_for_one_testing(
        self, tmp_path: Path, move_on: Callable[[Ticket, GitForge], None]
    ) -> None:
        ticket, forge = _tested_ticket(tmp_path / "checkout")

        move_on(ticket, forge)

        assert head_moved_since_testing(ticket) is True
        ticket.retest_after_new_head()
        ticket.save()
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.CODED
        assert len(_tasks(ticket, "testing")) == 1

    def test_a_git_that_fails_leaves_the_head_moved(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        ticket, forge = _tested_ticket(tmp_path / "checkout")
        _one_plan_commit(ticket, forge)

        def unreadable(**_kwargs: object) -> bool:
            raise OSError

        monkeypatch.setattr("teatree.core.models.plan_only_delta.git.check", unreadable)

        assert head_moved_since_testing(ticket) is True

    def test_a_ticket_tested_before_heads_were_recorded_is_still_tested_again(self, tmp_path: Path) -> None:
        ticket, forge = _tested_ticket(tmp_path / "checkout")
        ticket.merge_extra(pop_keys=[TESTED_HEAD_KEY])
        _one_plan_commit(ticket, forge)

        assert head_moved_since_testing(ticket) is True


@pytest.mark.django_db
@pytest.mark.usefixtures(published_e2e_requests.__name__)
class TestTheSweepLeavesATestedTicketWithItsRunAfterAPlanOnlyCommit:
    def _recorded_run(self, ticket: Ticket, forge: GitForge) -> None:
        E2eMandatoryRun.record_evidence(
            ticket=ticket,
            head_sha=forge.head,
            spec=SPEC,
            evidence=E2eRunEvidence(result="green", posted_url=NOTE, target="dev"),
        )

    def test_a_plan_only_commit_mints_neither_a_retest_nor_a_new_e2e(self, tmp_path: Path) -> None:
        ticket, forge = _tested(tmp_path / "checkout", changed=VISIBLE)
        self._recorded_run(ticket, forge)
        _failed(ticket, "reviewing", hours_ago=1)
        _move_head(forge, {PLAN: "the run passed"})

        outcome = _outcome_of(ticket)

        ticket.refresh_from_db()
        assert outcome.action.startswith("scheduled reviewing task")
        assert ticket.state == Ticket.State.TESTED
        assert _tasks(ticket, "testing") == []
        assert _tasks(ticket, "e2e") == []
        assert _open(ticket) == ["reviewing"]

    def test_a_source_commit_after_the_run_still_mints_the_retest(self, tmp_path: Path) -> None:
        ticket, forge = _tested(tmp_path / "checkout", changed=VISIBLE)
        self._recorded_run(ticket, forge)
        _failed(ticket, "reviewing", hours_ago=1)
        _move_head(forge, {PLAN: "the run passed", "libs/feature/src/lib/more.ts": "more"})

        outcome = _outcome_of(ticket)

        ticket.refresh_from_db()
        assert outcome.action.startswith("scheduled testing task")
        assert ticket.state == Ticket.State.CODED
        assert [task.phase for task in Task.objects.filter(ticket=ticket, status=Task.Status.PENDING)] == ["testing"]
