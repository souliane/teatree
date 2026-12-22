"""A push onto its own merge request's head that a colleague approved, or its queue holds, needs a blocking reason."""

from contextlib import AbstractContextManager
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from teatree.core.forge_push import push_branch
from teatree.core.forge_push_verdict import PushFailure
from teatree.core.models import BranchUpdateAttempt, PullRequest, RedMrFixAttempt, Ticket, Worktree
from teatree.core.push.onto_approved_head import APPROVED_HEAD_PUSHES, approved_head_line
from teatree.core.review.approved_head import (
    FRESHNESS,
    HEAD_UNREAD,
    MERGE_REWORK,
    NOTHING_TO_PUSH,
    OWNER_ORDER,
    QUEUE_UNREAD,
)
from teatree.forge_client.github_pull_request import GitHubPullRequest
from teatree.forge_client.gitlab_merge_request import MergeRequestUnreadableError
from teatree.loop.own_mr_fix_rounds import claim_fix_round
from teatree.merge_gates.merge_rework import schedule_merge_rework
from teatree.seam_default.merge_request_facet import MergeRequestHooks
from tests._approval_fakes import forge_holding
from tests._merge_chain_fixtures import record_plan
from tests.teatree_core.push._factory_repo import BOT, FactoryRepoCase

MR = "https://github.com/acme/app/pull/7"
SLUG = "acme/app"


class TestAPushOntoAnApprovedMergeRequest(FactoryRepoCase):
    def setUp(self) -> None:
        super().setUp()
        self.declare()
        self.repo.commit("feature", acting_as=BOT)
        assert push_branch(repo=self.repo.path).ok
        self.approved = self.repo.git("rev-parse", "HEAD")
        self.ticket = Ticket.objects.create(
            issue_url="https://github.com/acme/app/issues/3", extra={"pr_url_by_branch": {"topic": MR}}
        )
        Worktree.objects.create(
            overlay="test",
            ticket=self.ticket,
            repo_path=SLUG,
            branch="topic",
            extra={"worktree_path": str(self.repo.path)},
        )
        PullRequest.objects.create(ticket=self.ticket, url=MR, repo=SLUG, iid="7")
        self.repo.commit("test_pin.py", acting_as=BOT)

    def _approved_at_the_remote_head(self) -> AbstractContextManager[MagicMock]:
        return patch(
            "teatree.core.review.approved_head.colleague_approved",
            side_effect=lambda url, head: "a-colleague" if (url, head) == (MR, self.approved) else "",
        )

    def _remote_tip(self) -> str:
        return self.repo.git("ls-remote", "origin", "refs/heads/topic").split()[0]

    def _board_line(self) -> str:
        self.ticket.refresh_from_db()
        return approved_head_line(self.ticket.extra, MR)

    def test_a_test_only_commit_is_refused_and_the_board_names_why(self) -> None:
        with self._approved_at_the_remote_head():
            outcome = push_branch(repo=self.repo.path)

        assert not outcome.ok
        assert outcome.failure is PushFailure.GATE_REFUSED
        assert outcome.detail.startswith(f"{NOTHING_TO_PUSH}: a-colleague approved {self.approved[:8]}")
        assert self._remote_tip() == self.approved
        assert self._board_line() == outcome.detail
        assert self.ticket.extra[APPROVED_HEAD_PUSHES][MR]["head"] == self.approved

    def test_an_approval_state_the_forge_cannot_answer_holds_the_push(self) -> None:
        overlay = SimpleNamespace(approved_at_head=MergeRequestHooks.approved_at_head, train_car=None)
        with (
            patch("teatree.core.review.approved_head.get_all_overlays", return_value={"instance": overlay}),
            patch.object(GitHubPullRequest, "for_url", side_effect=MergeRequestUnreadableError(MR, "reading login")),
        ):
            outcome = push_branch(repo=self.repo.path)

        assert not outcome.ok
        assert outcome.detail.startswith(f"the approval state of {MR} could not be read")
        assert outcome.detail.endswith("; the push waits")
        assert self._remote_tip() == self.approved
        assert self._board_line() == outcome.detail

    def test_a_head_in_its_merge_queue_is_refused(self) -> None:
        with forge_holding(car="queue-entry-1"):
            outcome = push_branch(repo=self.repo.path)

        assert outcome.detail.startswith(f"{NOTHING_TO_PUSH}: {self.approved[:8]} is in its merge queue")
        assert self._remote_tip() == self.approved

    def test_a_merge_queue_state_the_forge_cannot_answer_holds_the_push(self) -> None:
        with forge_holding(car=None):
            outcome = push_branch(repo=self.repo.path)

        assert not outcome.ok
        assert outcome.detail == f"{QUEUE_UNREAD}{MR} could not be read; the push waits"
        assert self._remote_tip() == self.approved
        assert self._board_line() == outcome.detail

    def test_a_refusal_leaves_the_board_once_the_head_is_no_longer_held(self) -> None:
        with self._approved_at_the_remote_head():
            assert not push_branch(repo=self.repo.path).ok
        assert self._board_line().startswith(NOTHING_TO_PUSH)

        with forge_holding():
            assert push_branch(repo=self.repo.path).ok

        assert self._board_line() == ""

    def _reset_the_remote_to_the_approved_head(self) -> None:
        self.repo.git("push", "-q", "--force", "origin", f"{self.approved}:refs/heads/topic")

    def test_each_blocking_fix_round_claimed_on_the_approved_head_takes_the_push_and_is_named(self) -> None:
        for payload in (
            {"fix_kind": RedMrFixAttempt.Kind.CI_RED},
            {"fix_kind": RedMrFixAttempt.Kind.MERGE_CONFLICT},
            {"fix_kind": RedMrFixAttempt.Kind.REVIEW_FINDINGS},
            {"fix_kind": RedMrFixAttempt.Kind.REVIEW_FINDINGS, "activity_key": 1},
        ):
            with self.subTest(payload=payload):
                with self._approved_at_the_remote_head():
                    assert claim_fix_round({**payload, "pr_url": MR, "head_sha": self.approved})
                    outcome = push_branch(repo=self.repo.path)
                assert outcome.ok, outcome.detail
                held = f"a-colleague approved {self.approved[:8]}"
                assert self._board_line().startswith(f"a push may go onto it although {held}: it carries ")
                RedMrFixAttempt.objects.all().delete()
                self._reset_the_remote_to_the_approved_head()

    def test_a_merge_rework_round_on_the_approved_head_takes_the_push(self) -> None:
        Ticket.objects.filter(pk=self.ticket.pk).update(role=Ticket.Role.AUTHOR, state=Ticket.State.REVIEW_REQUESTED)
        self.ticket.refresh_from_db()
        record_plan(self.ticket)
        lines = ["the branch conflicts with its target"]
        assert schedule_merge_rework(self.ticket, url=MR, head=self.approved, lines=lines).task is not None

        with self._approved_at_the_remote_head():
            outcome = push_branch(repo=self.repo.path)

        assert outcome.ok, outcome.detail
        assert self._board_line().endswith(f"it carries {MERGE_REWORK}")

    def test_an_unreadable_remote_head_holds_the_push(self) -> None:
        unread = SimpleNamespace(observe=lambda _forge, *, branch, env: SimpleNamespace(reachable=False, sha=""))
        with patch("teatree.core.push.onto_approved_head.ObservedRemoteRef", unread), forge_holding():
            outcome = push_branch(repo=self.repo.path)

        assert not outcome.ok
        assert outcome.detail == f"{HEAD_UNREAD}{MR} could not be read; the push waits"
        assert self._remote_tip() == self.approved

    def test_a_push_that_adds_nothing_to_the_approved_head_is_not_refused(self) -> None:
        self.repo.git("reset", "-q", "--hard", self.approved)

        with self._approved_at_the_remote_head():
            outcome = push_branch(repo=self.repo.path)

        assert outcome.ok, outcome.detail
        assert self._remote_tip() == self.approved

    def test_a_leased_push_that_would_rewind_the_approved_head_is_refused(self) -> None:
        self.repo.git("reset", "-q", "--hard", f"{self.approved}~1")

        with self._approved_at_the_remote_head():
            outcome = push_branch(repo=self.repo.path, force_with_lease=True)

        assert not outcome.ok
        assert self._remote_tip() == self.approved

    def test_the_freshness_update_its_merge_needs_takes_the_push(self) -> None:
        BranchUpdateAttempt.objects.create(slug=SLUG, pr_id=7, head_sha=self.approved, pr_url=MR)

        with self._approved_at_the_remote_head():
            outcome = push_branch(repo=self.repo.path)

        assert outcome.ok, outcome.detail
        assert self._board_line().endswith(f"it carries {FRESHNESS}")

    def test_the_owners_order_takes_the_push(self) -> None:
        with (
            self._approved_at_the_remote_head(),
            patch("teatree.core.review.approved_head.owner_order", return_value=object()),
        ):
            outcome = push_branch(repo=self.repo.path)

        assert outcome.ok, outcome.detail
        assert self._board_line().endswith(f"it carries {OWNER_ORDER}")
