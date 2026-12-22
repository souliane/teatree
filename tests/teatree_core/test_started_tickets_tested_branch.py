"""A TESTED author ticket with no open task is owed the step its state implies, not always the self-review."""

from pathlib import Path

import pytest
from django.test import TestCase

from teatree.core.factory.task_retirement import retire_if_irrelevant
from teatree.core.models import E2eMandatoryRun, PullRequest, Task, TaskAttempt, Ticket
from teatree.core.models.ticket_retest import TESTED_HEAD_KEY
from teatree.core.models.transition import TicketTransition
from tests._git_forge_fixtures import GitForge
from tests._merge_chain_fixtures import planned_ticket
from tests._published_e2e_requests import publish_e2e_checkout, published_e2e_requests
from tests._stranded_fixtures import git
from tests.teatree_core.test_e2e_bypass_honoured_at_every_call_site import (
    CLIENT,
    CLIENT_ISSUE,
    MR_URL,
    PASSED_TESTS,
    SPEC,
    VISIBLE,
    _bypass,
    _checkout,
    _finish,
    _worktree,
)
from tests.teatree_started_tickets.test_started_tickets import _ago, _failed, _outcome_of, _owner_questions

pytestmark = pytest.mark.usefixtures("e2e_scene", published_e2e_requests.__name__)

_HIDDEN = "docs/api-notes.md"


def _publish(forge: GitForge) -> None:
    """Push the checkout's branch to a bare origin, as every checkout a started ticket has is."""
    origin = forge.root.with_name("origin.git")
    if not origin.exists():
        git("init", "-q", "--bare", "-b", "main", str(origin), cwd=forge.root.parent)
        forge._git("remote", "add", "origin", str(origin))
        forge._git("push", "-q", "origin", "main")
    forge._git("push", "-q", "origin", "feature")


def _move_head(forge: GitForge, files: dict[str, str]) -> None:
    forge.commit(files)
    _publish(forge)
    publish_e2e_checkout(MR_URL, str(forge.root))


def _tested(
    root: Path, *, changed: str = _HIDDEN, idle_hours: float = 48, with_mr: bool = True
) -> tuple[Ticket, GitForge]:
    forge = _checkout(root, changed)
    _publish(forge)
    ticket = planned_ticket(Ticket.State.TESTED)
    ticket.issue_url = CLIENT_ISSUE
    ticket.save()
    if with_mr:
        PullRequest.objects.create(ticket=ticket, overlay="t3-teatree", url=MR_URL, repo=CLIENT, iid="9001")
        publish_e2e_checkout(MR_URL, str(forge.root))
    ticket.merge_extra(set_keys={TESTED_HEAD_KEY: forge.head})
    _worktree(ticket, "example-client", forge)
    transition = TicketTransition.objects.create(ticket=ticket, from_state="coded", to_state=Ticket.State.TESTED)
    TicketTransition.objects.filter(pk=transition.pk).update(created_at=_ago(idle_hours))
    return ticket, forge


def _tasks(ticket: Ticket, phase: str) -> list[Task]:
    return list(ticket.tasks.filter(phase=phase).order_by("pk"))


def _open(ticket: Ticket) -> list[str]:
    return sorted(ticket.tasks.filter(status__in=Task.Status.active()).values_list("phase", flat=True))


def _quiet_for_hours(ticket: Ticket, hours: float) -> None:
    TaskAttempt.objects.filter(task__ticket=ticket).update(started_at=_ago(hours))


class TestAMovedHeadIsRetestedOnce(TestCase):
    @pytest.fixture(autouse=True)
    def _inject_tmp_path(self, tmp_path: Path) -> None:
        self._tmp_path = tmp_path

    def test_a_failed_self_review_at_a_head_that_moved_mints_one_retest_and_no_review(self) -> None:
        ticket, forge = _tested(self._tmp_path / "checkout")
        _failed(ticket, "reviewing", hours_ago=1)
        _move_head(forge, {"docs/more.md": "more"})

        outcome = _outcome_of(ticket)

        ticket.refresh_from_db()
        assert outcome.action.startswith("scheduled testing task")
        assert ticket.state == Ticket.State.CODED
        assert _open(ticket) == ["testing"]
        assert len(_tasks(ticket, "reviewing")) == 1

    def test_a_second_sweep_at_the_same_head_mints_nothing_more(self) -> None:
        ticket, forge = _tested(self._tmp_path / "checkout")
        _failed(ticket, "reviewing", hours_ago=1)
        _move_head(forge, {"docs/more.md": "more"})
        _outcome_of(ticket)

        second = _outcome_of(ticket)

        assert second.action.startswith("none")
        assert len(_tasks(ticket, "testing")) == 1
        assert _open(ticket) == ["testing"]

    def test_once_the_retest_ran_the_same_head_is_not_retested_again(self) -> None:
        ticket, forge = _tested(self._tmp_path / "checkout")
        _failed(ticket, "reviewing", hours_ago=1)
        _move_head(forge, {"docs/more.md": "more"})
        _outcome_of(ticket)
        _finish(ticket, "testing", PASSED_TESTS)
        ticket.tasks.filter(status=Task.Status.PENDING).update(status=Task.Status.COMPLETED)
        _quiet_for_hours(ticket, 3)

        outcome = _outcome_of(ticket)

        ticket.refresh_from_db()
        assert ticket.extra[TESTED_HEAD_KEY] == forge.head
        assert outcome.action.startswith("scheduled reviewing task")
        assert len(_tasks(ticket, "testing")) == 1
        assert _open(ticket) == ["reviewing"]

    def test_a_head_that_moved_waits_out_the_idle_grace_like_any_other_idle_ticket(self) -> None:
        ticket, forge = _tested(self._tmp_path / "checkout", idle_hours=1)
        _move_head(forge, {"docs/more.md": "more"})

        outcome = _outcome_of(ticket)

        ticket.refresh_from_db()
        assert outcome.action.startswith("none")
        assert ticket.state == Ticket.State.TESTED
        assert _open(ticket) == []

    def test_a_dirty_checkout_on_the_retest_path_is_investigated_once_with_no_card_and_no_loop(self) -> None:
        ticket, forge = _tested(self._tmp_path / "checkout")
        _failed(ticket, "reviewing", hours_ago=1)
        _move_head(forge, {"docs/more.md": "more"})
        (forge.root / "README.txt").write_text("edited and not committed")

        first = _outcome_of(ticket)
        tasks_after_the_halt = ticket.tasks.count()
        second = _outcome_of(ticket)

        assert first.action.startswith("investigating:"), first.action
        assert "uncommitted tracked changes" in _tasks(ticket, "debugging")[0].execution_reason
        assert _tasks(ticket, "coding") == []
        assert _tasks(ticket, "planning") == []
        assert _tasks(ticket, "testing") == []
        assert _owner_questions() == []
        assert second.action.startswith("none")
        assert ticket.tasks.count() == tasks_after_the_halt
        assert (forge.root / "README.txt").read_text() == "edited and not committed"

    def test_a_second_dirty_halt_of_the_same_ticket_asks_once_and_mints_nothing(self) -> None:
        ticket, forge = _tested(self._tmp_path / "checkout")
        _failed(ticket, "reviewing", hours_ago=1)
        _move_head(forge, {"docs/more.md": "more"})
        (forge.root / "README.txt").write_text("edited and not committed")
        _outcome_of(ticket)
        ticket.tasks.filter(status=Task.Status.PENDING).update(status=Task.Status.COMPLETED)
        Ticket.objects.filter(pk=ticket.pk).update(state=Ticket.State.TESTED)
        _quiet_for_hours(ticket, 3)
        tasks_after_the_first_halt = ticket.tasks.count()

        again = _outcome_of(ticket)

        assert again.action.startswith("asked the owner"), again.action
        assert ticket.tasks.count() == tasks_after_the_first_halt
        assert len(_owner_questions()) == 1


class TestAnE2eThatRanNothingIsScheduledOncePerHead(TestCase):
    @pytest.fixture(autouse=True)
    def _inject_tmp_path(self, tmp_path: Path) -> None:
        self._tmp_path = tmp_path

    def _ended_without_a_run(self, ticket: Ticket) -> None:
        _finish(ticket, "e2e", {})
        _quiet_for_hours(ticket, 3)

    def test_an_e2e_task_that_ended_without_a_run_mints_one_e2e_keyed_to_the_head(self) -> None:
        ticket, forge = _tested(self._tmp_path / "checkout", changed=VISIBLE)
        self._ended_without_a_run(ticket)

        outcome = _outcome_of(ticket)

        ticket.refresh_from_db()
        assert outcome.action.startswith("scheduled e2e task")
        assert ticket.state == Ticket.State.TESTED
        assert _open(ticket) == ["e2e"]
        assert f"head {forge.head[:12]}" in _tasks(ticket, "e2e")[-1].execution_reason
        assert _tasks(ticket, "reviewing") == []

    def test_a_second_sweep_while_that_e2e_is_open_mints_nothing(self) -> None:
        ticket, _forge = _tested(self._tmp_path / "checkout", changed=VISIBLE)
        self._ended_without_a_run(ticket)
        _outcome_of(ticket)

        second = _outcome_of(ticket)

        assert second.action.startswith("none")
        assert len(_tasks(ticket, "e2e")) == 2

    def test_an_e2e_that_ran_nothing_twice_at_one_head_mints_no_third_and_no_self_review(self) -> None:
        ticket, forge = _tested(self._tmp_path / "checkout", changed=VISIBLE)
        self._ended_without_a_run(ticket)
        _outcome_of(ticket)
        self._ended_without_a_run(ticket)

        third = _outcome_of(ticket)

        assert third.action.startswith("none: no review minted")
        assert len(_tasks(ticket, "e2e")) == 2
        assert f"head {forge.head[:12]}" in _tasks(ticket, "e2e")[-1].execution_reason
        assert _tasks(ticket, "reviewing") == []
        assert _open(ticket) == []

    def test_a_new_head_gets_its_own_e2e(self) -> None:
        ticket, forge = _tested(self._tmp_path / "checkout", changed=VISIBLE)
        self._ended_without_a_run(ticket)
        _outcome_of(ticket)
        self._ended_without_a_run(ticket)
        _move_head(forge, {"libs/feature/src/lib/more.ts": "more"})
        ticket.merge_extra(set_keys={TESTED_HEAD_KEY: forge.head})

        outcome = _outcome_of(ticket)

        assert outcome.action.startswith("scheduled e2e task")
        assert f"head {forge.head[:12]}" in _tasks(ticket, "e2e")[-1].execution_reason

    def test_a_recorded_bypass_at_the_head_goes_to_the_self_review(self) -> None:
        ticket, forge = _tested(self._tmp_path / "checkout", changed=VISIBLE)
        _bypass(ticket, forge.head)

        outcome = _outcome_of(ticket)

        assert outcome.action.startswith("scheduled reviewing task")
        assert _tasks(ticket, "e2e") == []
        assert _open(ticket) == ["reviewing"]

    def test_a_red_run_at_the_head_is_not_an_e2e_that_ran_nothing(self) -> None:
        ticket, forge = _tested(self._tmp_path / "checkout", changed=VISIBLE)
        E2eMandatoryRun.record(ticket=ticket, head_sha=forge.head, spec=SPEC, result="red", posted_url="")

        outcome = _outcome_of(ticket)

        assert outcome.action.startswith("scheduled reviewing task")
        assert _tasks(ticket, "e2e") == []


class TestNothingMovedAndNoE2eOwedKeepsTheSelfReview(TestCase):
    @pytest.fixture(autouse=True)
    def _inject_tmp_path(self, tmp_path: Path) -> None:
        self._tmp_path = tmp_path

    def test_a_ticket_that_needs_no_e2e_and_did_not_move_is_reviewed(self) -> None:
        ticket, _forge = _tested(self._tmp_path / "checkout")

        outcome = _outcome_of(ticket)

        assert outcome.action.startswith("scheduled reviewing task")
        assert _open(ticket) == ["reviewing"]

    def test_a_failed_review_at_an_unmoved_head_is_rerun_as_a_review(self) -> None:
        ticket, _forge = _tested(self._tmp_path / "checkout")
        _failed(ticket, "reviewing", hours_ago=1)

        outcome = _outcome_of(ticket)

        assert outcome.action.startswith("scheduled reviewing task")
        assert len(_tasks(ticket, "reviewing")) == 2
        assert _tasks(ticket, "testing") == []


class TestAVisibleChangeWithNoMergeRequestIsShippedBeforeItsE2e(TestCase):
    @pytest.fixture(autouse=True)
    def _inject_tmp_path(self, tmp_path: Path) -> None:
        self._tmp_path = tmp_path

    def test_the_sweep_mints_the_self_review_and_no_e2e_for_a_visible_change_with_no_merge_request(self) -> None:
        ticket, _forge = _tested(self._tmp_path / "checkout", changed=VISIBLE, with_mr=False)

        outcome = _outcome_of(ticket)

        assert outcome.action.startswith("scheduled reviewing task")
        assert _tasks(ticket, "e2e") == []
        assert _open(ticket) == ["reviewing"]
        assert "(head " not in _tasks(ticket, "reviewing")[0].execution_reason

    def test_a_pending_e2e_on_such_a_ticket_is_retired_by_the_admission_walk_and_the_self_review_follows(self) -> None:
        ticket, forge = _tested(self._tmp_path / "checkout", changed=VISIBLE, with_mr=False)
        Task.objects.bulk_create(  # a bulk insert sends no save signal: the row predates the admission rule
            [
                Task(
                    ticket=ticket,
                    session=ticket.sessions.create(agent_id="e2e"),
                    phase="e2e",
                    execution_reason=f"Auto-scheduled e2e (head {forge.head[:12]})",
                )
            ]
        )

        [pending] = _tasks(ticket, "e2e")
        retired = retire_if_irrelevant(pending, at="admission (test)")

        pending.refresh_from_db()
        assert retired
        assert pending.status == Task.Status.FAILED
        assert "the shipping step" in pending.failure_reason
        assert _open(ticket) == ["reviewing"]

    def test_an_e2e_that_ended_at_this_head_before_any_merge_request_does_not_keep_the_sweep_from_the_self_review(
        self,
    ) -> None:
        ticket, forge = _tested(self._tmp_path / "checkout", changed=VISIBLE, with_mr=False)
        Task.objects.bulk_create(
            [
                Task(
                    ticket=ticket,
                    session=ticket.sessions.create(agent_id="e2e"),
                    phase="e2e",
                    status=Task.Status.FAILED,
                    execution_reason=f"Auto-scheduled e2e (head {forge.head[:12]})",
                )
            ]
        )

        outcome = _outcome_of(ticket)

        assert outcome.action.startswith("scheduled reviewing task")
        assert _open(ticket) == ["reviewing"]

    def test_the_sweep_keeps_minting_the_e2e_once_per_head_when_the_merge_request_exists(self) -> None:
        ticket, forge = _tested(self._tmp_path / "checkout", changed=VISIBLE)

        outcome = _outcome_of(ticket)

        assert outcome.action.startswith("scheduled e2e task")
        assert f"head {forge.head[:12]}" in _tasks(ticket, "e2e")[-1].execution_reason
