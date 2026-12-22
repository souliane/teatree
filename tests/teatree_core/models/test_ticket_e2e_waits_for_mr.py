"""The e2e task of a UI ticket is minted once its merge request exists: the evidence is posted on that merge request."""

from pathlib import Path
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.models import PullRequest, Session, Task, Ticket, Worktree
from teatree.core.models.ticket_e2e_route import E2eFinding, E2eOutcome
from teatree.utils import git
from tests._overlay_hooks import StubOverlay
from tests._published_e2e_requests import PublishedE2eRequests
from tests.factories import planned_ticket
from tests.teatree_core.conftest import record_testing_pass_for_test
from tests.teatree_core.models._shared import _init_repo_with_branch

_ROUTE = "teatree.core.models.ticket_e2e_route"
_MR_URL = "https://example.com/acme/web/-/merge_requests/7"


class TestE2eWaitsForTheMergeRequest(TestCase):
    @pytest.fixture(autouse=True)
    def _inject_tmp_path(self, tmp_path: Path) -> None:
        self._tmp_path = tmp_path

    def setUp(self) -> None:
        self.ticket = planned_ticket(
            overlay="acme", role=Ticket.Role.AUTHOR, state=Ticket.State.CODED, issue_url="https://example.com/i/41"
        )
        self.repo = self._tmp_path / "web"
        _init_repo_with_branch(self.repo, branch="feature", commits_ahead=1)
        git.run_strict(repo=str(self.repo), args=["update-ref", "refs/remotes/origin/main", "refs/heads/main"])
        Worktree.objects.create(
            ticket=self.ticket, repo_path="web", branch="feature", extra={"worktree_path": str(self.repo)}
        )
        overlay = StubOverlay()
        overlay.config.gitlab_url = "https://example.com/api/v4"
        overlay.config.workspace_repos = ["acme/web"]
        self.forge = PublishedE2eRequests()
        self.enterContext(self.forge.serving())
        self.enterContext(
            patch(
                "teatree.core.overlay_loader._discover_overlays", return_value={"t3-teatree": overlay, "acme": overlay}
            )
        )

    def _open_mr(self, *, state: str = PullRequest.State.OPEN) -> None:
        PullRequest.objects.create(
            ticket=self.ticket, overlay="acme", url=_MR_URL, repo="acme/web", iid="7", state=state
        )
        self.forge.publish_checkout(_MR_URL, str(self.repo))

    def _after_testing(self) -> Task:
        with patch(f"{_ROUTE}.change_needs_e2e", return_value=True):
            return self.ticket.schedule_after_testing()

    def _ship(self) -> None:
        self.ticket.state = Ticket.State.SELF_REVIEWED
        self.ticket.save()
        with (
            patch(f"{_ROUTE}.e2e_finding", return_value=E2eFinding(E2eOutcome.NO_RUN)),
            patch.object(Ticket, "refuse_unless_shippable"),
        ):
            self.ticket.ship()
            self.ticket.save()

    def _e2e_tasks(self) -> list[Task]:
        return list(Task.objects.filter(ticket=self.ticket, phase="e2e"))

    def test_a_ui_ticket_with_no_merge_request_goes_to_its_self_review_and_mints_no_e2e(self) -> None:
        task = self._after_testing()

        assert task.phase == "reviewing"
        assert self._e2e_tasks() == []

    def test_a_ui_ticket_with_an_open_merge_request_still_gets_its_e2e(self) -> None:
        self._open_mr()

        task = self._after_testing()

        assert task.phase == "e2e"

    def test_a_settled_merge_request_is_not_one_the_evidence_can_go_on(self) -> None:
        for state in (PullRequest.State.MERGED, PullRequest.State.CLOSED):
            with self.subTest(state=state):
                PullRequest.objects.all().delete()
                self._open_mr(state=state)

                assert self._after_testing().phase == "reviewing"

    def test_the_e2e_follows_the_merge_request_once_and_only_once(self) -> None:
        assert self._after_testing().phase == "reviewing"
        self._open_mr()

        self._ship()
        self._ship()

        [task] = self._e2e_tasks()
        head = git.head_sha(repo=str(self.repo))
        assert f"head {head[:12]}" in task.execution_reason


class TestATicketWithNoMergeRequestOwesNoE2e(TestCase):
    def test_a_passing_testing_completion_schedules_the_review_when_the_overlay_does_not_load(self) -> None:
        ticket = planned_ticket(overlay="not-installed", role=Ticket.Role.AUTHOR, state=Ticket.State.CODED)
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="testing")
        record_testing_pass_for_test(task)

        task._advance_ticket()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.TESTED
        assert list(ticket.tasks.filter(phase="reviewing").values_list("status", flat=True)) == [Task.Status.PENDING]
