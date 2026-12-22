"""A branch whose merge request only its ship push may open is never opened over the API by the owed step."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.tasks import TaskResultStatus
from django.utils import timezone
from django_tasks_db.models import DBTaskResult

from teatree.core.models import PullRequest, Ticket, Worktree
from teatree.core.push.new_merge_request import NewMergeRequest
from teatree.core.push.opening_commit import NEXT_COMMIT, OpeningPlan
from teatree.core.push.pr_withheld import CI_DEFINITION_PR_SKIP, HELD_MERGE_REQUEST, OPEN_REQUEST_UNREAD_PR_SKIP
from teatree.core.review.mr_text import MrText
from teatree.started_tickets import owed_merge_request, push_job
from tests._declared_repos import declaring
from tests._git_repo import make_git_repo, run_git

_PRODUCT = "example-group/example-product"
_BRANCH = "ac/42-feat-the-change"
_MR = f"https://gitlab.example/{_PRODUCT}/-/merge_requests/9"
_OPENING = "teatree.forge_identity.merge_request_opening.new_merge_request"
_PLAN = "teatree.forge_identity.merge_request_opening.opening_plan"
_MERGES = OpeningPlan(merge_from="refs/remotes/origin/main")
_OPENS = NewMergeRequest(target="main", text=MrText("feat: the change", "feat: the change\n\nWhy."))
_CI_WAIT = "the CI definition change of the branch to be approved by an admin"
_QUEUE = "teatree.started_tickets.owed_merge_request.push_job.queue"
_IN_FLIGHT = "teatree.started_tickets.owed_merge_request.push_job.push_in_flight"
_API = "teatree.started_tickets.owed_merge_request.ensure_remote_pr"


@pytest.fixture
def ticket(tmp_path: Path) -> Ticket:
    checkout = make_git_repo(tmp_path / "checkout")
    run_git(checkout, "remote", "add", "origin", f"https://gitlab.example/{_PRODUCT}.git")
    run_git(checkout, "checkout", "-q", "-b", _BRANCH)
    run_git(checkout, "commit", "-q", "--allow-empty", "-m", "feat: the change")
    owner = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.PR_OPENED)
    Worktree.objects.create(
        ticket=owner,
        overlay="t3-teatree",
        repo_path="example-product",
        branch="42-ticket",
        extra={"worktree_path": str(checkout)},
    )
    return owner


def _refused_by_the_checks(ticket: Ticket, sha: str, detail: str) -> None:
    refused = push_job.Push(
        path="", branch=_BRANCH, sha=sha, landed=False, pushed_sha="", detail=detail, notes="", checks_refused=True
    )
    DBTaskResult.objects.create(
        task_path=push_job.push_stranded_branches.module_path,
        status=TaskResultStatus.SUCCESSFUL,
        args_kwargs={"args": [ticket.pk, []], "kwargs": {}},
        backend_name="default",
        queue_name=push_job.push_stranded_branches.queue_name,
        finished_at=timezone.now(),
        return_value={"pushes": [refused]},
    )


def _owed(ticket: Ticket) -> owed_merge_request.Opened:
    return owed_merge_request.open_owed(ticket, ((_PRODUCT, _BRANCH),), title="feat: the change")


@pytest.mark.django_db
class TestAPushOnlyMergeRequestIsOpenedByTheShipPush:
    def test_no_open_request_queues_the_ship_push_and_shows_the_hold(self, ticket: Ticket, tmp_path: Path) -> None:
        head = run_git(tmp_path / "checkout", "rev-parse", "HEAD")
        api = MagicMock(side_effect=AssertionError("opened over the API"))

        with (
            patch(_OPENING, return_value=_OPENS),
            patch(_PLAN, return_value=_MERGES),
            patch(_QUEUE, return_value="job-0001") as queued,
            patch(_API, api),
        ):
            opened = _owed(ticket)

        [(request,)] = [call.args[1] for call in queued.call_args_list]
        assert request == {"path": str(tmp_path / "checkout"), "branch": _BRANCH, "sha": head}
        assert opened.urls == ()
        assert opened.held == ((_BRANCH, f"{HELD_MERGE_REQUEST}the ship push of {_BRANCH} (job job-0001)"),)
        assert f"held: {_BRANCH}: {HELD_MERGE_REQUEST}the ship push" in opened.words()

    def test_a_push_in_flight_holds_and_queues_no_second_one(self, ticket: Ticket) -> None:
        with (
            patch(_OPENING, return_value=_OPENS),
            patch(_PLAN, return_value=_MERGES),
            patch(_IN_FLIGHT, return_value=SimpleNamespace(id="job-0002-in-flight")),
            patch(_QUEUE) as queued,
            patch(_API) as api,
        ):
            opened = _owed(ticket)

        assert opened.held == ((_BRANCH, f"{HELD_MERGE_REQUEST}the ship push of {_BRANCH} (job job-0002, in flight)"),)
        assert queued.call_count == api.call_count == 0

    def test_the_request_the_push_opened_is_recorded_without_another_push(self, ticket: Ticket) -> None:
        with (
            patch(_OPENING, return_value=NewMergeRequest(target="main", open_url=_MR)),
            patch(_QUEUE) as queued,
            patch(_API) as api,
        ):
            opened = _owed(ticket)

        assert opened.urls == (_MR,)
        assert queued.call_count == api.call_count == 0
        assert PullRequest.objects.get(ticket=ticket).url == _MR

    def test_a_withheld_opening_holds_with_the_checks_reason_and_pushes_nothing(self, ticket: Ticket) -> None:
        unread = f"whether branch {_BRANCH!r} already has an open pull request could not be read, so none is opened"
        for status, reason in ((OPEN_REQUEST_UNREAD_PR_SKIP, unread), (CI_DEFINITION_PR_SKIP, _CI_WAIT)):
            withheld = NewMergeRequest(target="main", withheld=(status, reason))
            with patch(_OPENING, return_value=withheld), patch(_QUEUE) as queued, patch(_API) as api:
                opened = _owed(ticket)

            assert opened.held == ((_BRANCH, reason),)
            assert f"held: {_BRANCH}: {reason}" in opened.words()
            assert queued.call_count == api.call_count == 0

    def test_a_held_opening_is_read_again_each_check_and_queues_no_push(self, ticket: Ticket) -> None:
        settled = "https://gitlab.example/example-group/example-product/-/merge_requests/7"
        holds = (
            f"{HELD_MERGE_REQUEST}a person: {settled} of {_BRANCH} was closed or merged, so its push opens no new one",
            f"the work of {_BRANCH} is already in main, so its push opens no merge request",
            f"{HELD_MERGE_REQUEST}a person to merge main into {_BRANCH}: it conflicts in change.txt",
            NEXT_COMMIT,
        )
        for hold in holds:
            with (
                patch(_OPENING, return_value=_OPENS),
                patch(_PLAN, return_value=OpeningPlan(held=hold)),
                patch(_QUEUE) as queued,
                patch(_API) as api,
            ):
                checks = [_owed(ticket), _owed(ticket)]

            assert [opened.held for opened in checks] == [((_BRANCH, hold),)] * 2
            assert queued.call_count == api.call_count == 0

    def test_the_target_moving_queues_the_one_push_that_opens_it(self, ticket: Ticket) -> None:
        with (
            patch(_OPENING, return_value=_OPENS),
            patch(_PLAN, side_effect=[OpeningPlan(held=NEXT_COMMIT), _MERGES]),
            patch(_QUEUE, return_value="job-0003") as queued,
        ):
            waiting, moved = _owed(ticket), _owed(ticket)

        assert waiting.held == ((_BRANCH, NEXT_COMMIT),)
        assert moved.held == ((_BRANCH, f"{HELD_MERGE_REQUEST}the ship push of {_BRANCH} (job job-0003)"),)
        assert queued.call_count == 1

    def test_a_push_the_checks_refused_is_not_queued_again_until_the_branch_changes(
        self, ticket: Ticket, tmp_path: Path
    ) -> None:
        checkout = tmp_path / "checkout"
        refused = "gate_refused: refuse: the lint check failed"
        _refused_by_the_checks(ticket, run_git(checkout, "rev-parse", "HEAD"), refused)

        with (
            patch(_OPENING, return_value=_OPENS),
            patch(_PLAN, return_value=_MERGES),
            patch(_QUEUE, return_value="job-0004") as queued,
        ):
            held = _owed(ticket)
            run_git(checkout, "commit", "-q", "--allow-empty", "-m", "fix: the lint finding")
            repaired = _owed(ticket)

        [(branch, why)] = held.held
        assert branch == _BRANCH
        assert why.startswith(f"{HELD_MERGE_REQUEST}a repair of {_BRANCH}")
        assert refused in why
        assert repaired.held == ((_BRANCH, f"{HELD_MERGE_REQUEST}the ship push of {_BRANCH} (job job-0004)"),)
        assert queued.call_count == 1

    def test_a_class_that_cannot_be_read_keeps_the_api_route_and_its_refusal(self, ticket: Ticket) -> None:
        refused = MagicMock(return_value={"error": "the repository's class cannot be read", "branch": _BRANCH})

        with declaring(readable=False), patch(_QUEUE) as queued, patch(_API, refused):
            opened = _owed(ticket)

        assert opened.refused == ((_BRANCH, "the repository's class cannot be read"),)
        assert (refused.call_count, queued.call_count) == (1, 0)
