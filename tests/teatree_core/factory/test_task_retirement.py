"""Retiring an open task its ticket no longer needs never strands the ticket and never touches live or unpushed work."""

import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase

from teatree.core.factory.task_relevance_health import task_relevance_signals
from teatree.core.factory.task_retirement import WAIT_SET_BY, Outcome, retire_if_irrelevant, retire_irrelevant
from teatree.core.modelkit.task_failure_taxonomy import NON_REPAIR_KINDS, SUPERSEDED_PREFIX, FailureKind
from teatree.core.models import PullRequest, Session, Task, Ticket, Worktree
from teatree.core.models.errors import InvalidTransitionError
from teatree.core.models.ticket_wanted_record import WantedVerdict
from teatree.utils.git import run_strict
from tests._issue_forge import record_closing_verdict
from tests.factories import TicketFactory, planned_ticket
from tests.teatree_core.factory._active_phase_fixture import allow_legacy_active_duplicates
from tests.teatree_core.models._shared import _init_repo_with_branch

_State = Ticket.State
_CAUSE = "the work this task was for has landed"


def _insert(ticket: Ticket, phase: str, *, status: str = Task.Status.PENDING) -> Task:
    session = Session.objects.create(ticket=ticket, agent_id=phase)
    # A bulk insert sends no save signal, so the row stands as one written before admission retired such tasks.
    return Task.objects.bulk_create([Task(ticket=ticket, session=session, phase=phase, status=status)])[0]


def _open(ticket: Ticket) -> list[Task]:
    return list(ticket.tasks.filter(status__in=Task.Status.active()).order_by("pk"))


@contextmanager
def _checkout(ticket: Ticket, *, push_feature: bool = True, commits_ahead: int = 1) -> Iterator[None]:
    """A checkout on ``feature``, *commits_ahead* commits past origin, holding ``feature`` only if *push_feature*."""
    with tempfile.TemporaryDirectory() as directory:
        repo = Path(directory) / "repo"
        remote = Path(directory) / "remote.git"
        _init_repo_with_branch(repo, branch="feature", commits_ahead=0)
        run_strict(repo=str(directory), args=["init", "--bare", str(remote)])
        run_strict(repo=str(repo), args=["remote", "add", "origin", str(remote)])
        run_strict(repo=str(repo), args=["push", "origin", "main", *(["feature"] if push_feature else [])])
        run_strict(repo=str(repo), args=["fetch", "origin"])
        for index in range(commits_ahead):
            (repo / f"pending{index}.txt").write_text("not pushed\n")
            run_strict(repo=str(repo), args=["add", f"pending{index}.txt"])
            run_strict(repo=str(repo), args=["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "pending"])
        Worktree.objects.create(
            ticket=ticket, repo_path=str(repo), branch="feature", extra={"worktree_path": str(repo)}
        )
        yield


class RetireAPendingTaskTests(TestCase):
    def test_a_pending_task_is_failed_as_superseded_and_stays_out_of_repair(self) -> None:
        task = _insert(TicketFactory(state=_State.MERGED), "testing")

        retirement = retire_irrelevant(task, cause=_CAUSE)

        task.refresh_from_db()
        assert retirement.outcome is Outcome.RETIRED
        assert task.status == Task.Status.FAILED
        assert task.failure_reason == f"{SUPERSEDED_PREFIX}{_CAUSE}"
        assert task.failure_kind == FailureKind.SUPERSEDED
        assert task.failure_kind in NON_REPAIR_KINDS
        assert retirement.next_step == f"none: the ticket is {_State.MERGED}"

    def test_a_cause_that_already_names_the_supersession_is_not_prefixed_twice(self) -> None:
        task = _insert(TicketFactory(state=_State.MERGED), "testing")

        retire_irrelevant(task, cause=f"{SUPERSEDED_PREFIX}{_CAUSE}")

        task.refresh_from_db()
        assert task.failure_reason == f"{SUPERSEDED_PREFIX}{_CAUSE}"

    def test_a_claimed_task_is_never_touched(self) -> None:
        task = _insert(TicketFactory(state=_State.MERGED), "testing", status=Task.Status.CLAIMED)

        retirement = retire_irrelevant(task, cause=_CAUSE)

        task.refresh_from_db()
        assert retirement.outcome is Outcome.KEPT_CLAIMED
        assert retirement.kept
        assert task.status == Task.Status.CLAIMED
        assert not task.failure_reason


class E2eWithNoMergeRequestTests(TestCase):
    def test_a_pending_e2e_with_no_merge_request_is_retired_and_the_self_review_is_minted(self) -> None:
        ticket = planned_ticket(role=Ticket.Role.AUTHOR, state=_State.TESTED, overlay="t3-teatree")
        task = _insert(ticket, "e2e")

        retired = retire_if_irrelevant(task, at="admission (test)")

        task.refresh_from_db()
        assert retired
        assert task.status == Task.Status.FAILED
        assert task.failure_reason.startswith(SUPERSEDED_PREFIX)
        assert [row.phase for row in _open(ticket)] == ["reviewing"]

    def test_a_pending_e2e_with_an_open_merge_request_is_left_to_run(self) -> None:
        ticket = planned_ticket(role=Ticket.Role.AUTHOR, state=_State.TESTED, overlay="t3-teatree")
        PullRequest.objects.create(
            ticket=ticket, overlay="t3-teatree", url="https://example.com/a/b/-/merge_requests/3", repo="a/b", iid="3"
        )
        task = _insert(ticket, "e2e")

        retired = retire_if_irrelevant(task, at="admission (test)")

        task.refresh_from_db()
        assert not retired
        assert task.status == Task.Status.PENDING


class UnpushedCheckoutTests(TestCase):
    def test_a_never_run_coding_task_with_unpushed_commits_is_kept_and_reported_apart(self) -> None:
        ticket = TicketFactory(state=_State.MERGED)
        task = _insert(ticket, "coding")

        with _checkout(ticket):
            out = StringIO()
            call_command("tasks", "retire-irrelevant", "--apply", stdout=out, stderr=StringIO())
            summaries = sorted(signal.summary for signal in task_relevance_signals().signals)

        task.refresh_from_db()
        assert task.status == Task.Status.PENDING
        assert f"task {task.pk}" in out.getvalue()
        assert Outcome.KEPT_UNPUSHED in out.getvalue()
        assert "retired 0, kept 1" in out.getvalue()
        assert summaries == ["irrelevant open tasks kept for unpushed checkout commits: 1"]

    def test_a_never_run_coding_task_on_a_never_pushed_branch_with_commits_is_kept(self) -> None:
        ticket = TicketFactory(state=_State.MERGED)
        task = _insert(ticket, "coding")

        with _checkout(ticket, push_feature=False):
            out = StringIO()
            call_command("tasks", "retire-irrelevant", "--apply", stdout=out, stderr=StringIO())

        task.refresh_from_db()
        assert task.status == Task.Status.PENDING
        assert Outcome.KEPT_UNPUSHED in out.getvalue()
        assert "retired 0, kept 1" in out.getvalue()

    def test_a_never_run_coding_task_on_a_never_pushed_branch_with_no_new_commit_is_retired(self) -> None:
        ticket = TicketFactory(state=_State.MERGED)
        task = _insert(ticket, "coding")

        with _checkout(ticket, push_feature=False, commits_ahead=0):
            retirement = retire_irrelevant(task, cause=_CAUSE)

        task.refresh_from_db()
        assert retirement.outcome is Outcome.RETIRED
        assert task.status == Task.Status.FAILED

    def test_a_never_run_coding_task_with_unpushed_commits_in_a_second_checkout_is_kept(self) -> None:
        ticket = TicketFactory(state=_State.MERGED)
        task = _insert(ticket, "coding")

        with _checkout(ticket, commits_ahead=0), _checkout(ticket):
            out = StringIO()
            call_command("tasks", "retire-irrelevant", "--apply", stdout=out, stderr=StringIO())

        task.refresh_from_db()
        assert task.status == Task.Status.PENDING
        assert Outcome.KEPT_UNPUSHED in out.getvalue()
        assert "retired 0, kept 1" in out.getvalue()

    def test_a_never_run_coding_task_whose_checkout_cannot_be_read_is_kept_and_reported_as_unknown(self) -> None:
        ticket = TicketFactory(state=_State.MERGED)
        task = _insert(ticket, "coding")

        with tempfile.TemporaryDirectory() as not_a_repo:
            Worktree.objects.create(
                ticket=ticket, repo_path=not_a_repo, branch="feature", extra={"worktree_path": not_a_repo}
            )
            summaries = sorted(signal.summary for signal in task_relevance_signals().signals)

        task.refresh_from_db()
        assert task.status == Task.Status.PENDING
        assert summaries == ["irrelevant open tasks kept because their checkout could not be read: 1"]

    def test_a_never_run_coding_task_whose_checkout_cannot_be_read_is_kept(self) -> None:
        ticket = TicketFactory(state=_State.MERGED)
        task = _insert(ticket, "coding")

        with tempfile.TemporaryDirectory() as not_a_repo:
            Worktree.objects.create(
                ticket=ticket, repo_path=not_a_repo, branch="feature", extra={"worktree_path": not_a_repo}
            )
            retirement = retire_irrelevant(task, cause=_CAUSE)

        task.refresh_from_db()
        assert retirement.outcome is Outcome.KEPT_UNREADABLE
        assert retirement.kept
        assert task.status == Task.Status.PENDING


class NextStepTests(TestCase):
    def test_a_tested_ticket_whose_only_task_is_retired_gets_a_review_in_the_same_transaction(self) -> None:
        ticket = planned_ticket(overlay="test", role=Ticket.Role.AUTHOR, state=_State.TESTED)
        stale = _insert(ticket, "testing")

        retirement = retire_irrelevant(stale, cause=_CAUSE)

        [review] = _open(ticket)
        assert retirement.outcome is Outcome.RETIRED
        assert review.phase == "reviewing"
        assert retirement.next_step == f"task {review.pk} (reviewing)"

    def test_a_coded_ticket_with_a_stale_duplicate_keeps_exactly_one_open_task(self) -> None:
        allow_legacy_active_duplicates()
        ticket = planned_ticket(overlay="test", role=Ticket.Role.AUTHOR, state=_State.CODED)
        _insert(ticket, "testing")
        newer = _insert(ticket, "testing")

        call_command("tasks", "retire-irrelevant", "--apply", stdout=StringIO(), stderr=StringIO())

        assert _open(ticket) == [newer]

    def test_a_refused_next_step_rolls_the_retirement_back(self) -> None:
        ticket = planned_ticket(overlay="test", role=Ticket.Role.AUTHOR, state=_State.TESTED)
        stale = _insert(ticket, "testing")

        with patch(
            "teatree.core.factory.task_retirement.schedule_for_state",
            side_effect=InvalidTransitionError("frozen carrier"),
        ):
            retirement = retire_irrelevant(stale, cause=_CAUSE)

        stale.refresh_from_db()
        assert retirement.outcome is Outcome.KEPT_REFUSED
        assert retirement.next_step == "refused: frozen carrier"
        assert stale.status == Task.Status.PENDING
        assert _open(ticket) == [stale]

    def test_a_ticket_whose_work_is_already_done_retires_its_task_and_mints_nothing(self) -> None:
        ticket = planned_ticket(overlay="test", role=Ticket.Role.AUTHOR, state=_State.TESTED)
        stale = _insert(ticket, "testing")
        record_closing_verdict(
            ticket, WantedVerdict(verdict="ALREADY_DONE", reason="its merged pull request delivered it")
        )

        retirement = retire_irrelevant(stale, cause=_CAUSE)

        assert retirement.outcome is Outcome.RETIRED
        assert retirement.next_step.startswith("none: ")
        assert _open(ticket) == []

    def test_a_ticket_in_review_mints_nothing_and_records_nothing(self) -> None:
        ticket = TicketFactory(state=_State.PR_OPENED)
        stale = _insert(ticket, "testing")

        retirement = retire_irrelevant(stale, cause=_CAUSE)

        ticket.refresh_from_db()
        assert retirement.next_step == f"none: the ticket is {_State.PR_OPENED}"
        assert _open(ticket) == []
        assert ticket.active_wait() is None

    def test_a_live_reviewer_ticket_left_with_no_task_records_a_wait(self) -> None:
        ticket = TicketFactory(state=_State.NOT_STARTED, role=Ticket.Role.REVIEWER)
        stale = _insert(ticket, "reviewing")

        retirement = retire_irrelevant(stale, cause=_CAUSE)

        ticket.refresh_from_db()
        wait = ticket.active_wait()
        assert wait is not None
        assert wait["set_by"] == WAIT_SET_BY
        assert f"task {stale.pk}" in wait["reason"]
        assert retirement.next_step.startswith("recorded wait until ")
        assert _open(ticket) == []
