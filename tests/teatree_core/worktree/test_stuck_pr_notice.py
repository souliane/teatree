import tempfile
from pathlib import Path

import django.test
import pytest

from teatree.cli.doctor.checks_pending_pr import check_pending_pull_requests
from teatree.core.fleet.wire import ClaimLoss
from teatree.core.models import DeferredQuestion, EscalationRequest, PendingPullRequest, Ticket, Worktree
from teatree.core.models.pending_pull_request import MAX_DRAIN_ATTEMPTS
from teatree.core.push.pr_withheld import HELD_MERGE_REQUEST
from teatree.core.worktree.stuck_pr_notice import (
    MARKER_PREFIX,
    ask_owner_about_stuck_pr,
    ask_owner_about_stuck_prs,
    plain_failure_cause,
)
from tests._git_repo import make_git_repo, run_git

FALLBACK = "The last attempt could not open the pull request."

CAUSES = {
    ClaimLoss.STOLEN: "Another run now holds the claim on this branch's work.",
    ClaimLoss.UNREADABLE: "The claim on this branch's work cannot be read, so its holder is unknown.",
    ClaimLoss.MISSING: "The claim this run held on the branch's work no longer exists.",
    ClaimLoss.UNPROVEN: "This run cannot prove the claim on the branch's work is still its own.",
    ClaimLoss.UNAVAILABLE: "The claim on this branch's work could not be checked.",
}


@pytest.mark.parametrize("loss", list(ClaimLoss))
def test_each_claim_loss_gets_its_own_plain_cause(loss: ClaimLoss) -> None:
    assert plain_failure_cause(f"Refusing to ship: {loss}.") == CAUSES[loss]


@pytest.mark.parametrize(
    ("error", "cause"),
    [
        ("branch not on remote yet", "The branch has not reached its remote yet."),
        (
            "refusing to ship: merging origin/main into 'feat/x' produced conflicts in: a.py.",
            "The branch conflicts with its target.",
        ),
        (
            "debt_delta_gate: this ship introduces 1 net-new tech-debt suppression(s) with no plan-manifest waiver",
            "A shipping gate is blocking the pull request.",
        ),
        (
            "PR budget spent: a ticket may hold 1 open PR(s) per repo, and ticket T already has 1 open PR(s)",
            "A shipping gate is blocking the pull request.",
        ),
    ],
)
def test_known_refusals_get_a_plain_cause(error: str, cause: str) -> None:
    assert plain_failure_cause(error) == cause


def test_a_held_request_names_what_it_waits_for() -> None:
    assert (
        plain_failure_cause(f"{HELD_MERGE_REQUEST}the owner's answer")
        == "The merge request waits for the owner's answer."
    )


@pytest.mark.parametrize("error", ["unknown: /secret/path", "the issue claim was refused", ""])
def test_cause_is_plain_and_does_not_replay_a_raw_error(error: str) -> None:
    assert plain_failure_cause(error) == FALLBACK


class ATicketlessBranchIsRefusedNotGuessed(django.test.TestCase):
    """A branch with no leading ``<number>-`` is a refusal, not a guess.

    The dropped case the migration accepts: an ad-hoc or hand-made branch that
    never went through ``t3 workspace ticket`` has no ticket number to resolve,
    so ``raise_card`` is never even called — no request, no card, and the
    obligation stays owed for the doctor to surface.
    """

    @staticmethod
    def _ticketless_row() -> PendingPullRequest:
        return PendingPullRequest.objects.owe(
            repo_path="/tmp/does-not-matter", branch="hand-made-fix", reason="push pending"
        )

    def test_no_request_or_card_is_created(self) -> None:
        ask_owner_about_stuck_pr(self._ticketless_row())

        assert EscalationRequest.objects.count() == 0
        assert not DeferredQuestion.objects.exists()

    def test_the_obligation_stays_owed_so_the_doctor_still_fails(self) -> None:
        row = self._ticketless_row()
        PendingPullRequest.objects.filter(pk=row.pk).update(drain_attempts=MAX_DRAIN_ATTEMPTS)

        ask_owner_about_stuck_pr(row)

        assert check_pending_pull_requests() is False


class ACollidingTicketNumberIsRefusedNotRaised(django.test.TestCase):
    """A branch number two tickets share is the same refusal as no ticket, and never costs the other rows."""

    def setUp(self) -> None:
        Ticket.objects.create(issue_url="https://github.com/acme/repo/issues/80")
        Ticket.objects.create(issue_url="https://gitlab.com/acme/other/-/issues/80")
        Ticket.objects.create(issue_url="https://github.com/acme/repo/issues/4001")
        self.checkout = self.enterContext(tempfile.TemporaryDirectory())

    def _owed(self, branch: str) -> PendingPullRequest:
        return PendingPullRequest.objects.owe(repo_path=self.checkout, branch=branch, reason="push pending")

    def test_no_request_or_card_is_created_and_nothing_is_raised(self) -> None:
        ask_owner_about_stuck_pr(self._owed("80-fix-x"))

        assert EscalationRequest.objects.count() == 0
        assert not DeferredQuestion.objects.exists()

    def test_the_other_overdue_rows_still_get_their_request(self) -> None:
        colliding, healthy = self._owed("80-fix-x"), self._owed("4001-fix-y")

        ask_owner_about_stuck_prs([colliding, healthy])

        markers = set(EscalationRequest.objects.values_list("dedupe_marker", flat=True))
        assert markers == {f"{MARKER_PREFIX}{healthy.pk}"}

    def test_the_obligation_stays_owed_so_the_doctor_still_fails(self) -> None:
        row = self._owed("80-fix-x")
        PendingPullRequest.objects.filter(pk=row.pk).update(drain_attempts=MAX_DRAIN_ATTEMPTS)

        ask_owner_about_stuck_pr(row)

        assert check_pending_pull_requests() is False


class AHeldRequestIsAskedAboutWhateverItsBranchIsCalled(django.test.TestCase):
    def test_the_branch_owner_gets_the_card_with_the_wait_as_its_cause(self) -> None:
        checkout = make_git_repo(Path(self.enterContext(tempfile.TemporaryDirectory())) / "repo")
        run_git(checkout, "remote", "add", "origin", "https://github.com/acme/repo.git")
        ticket = Ticket.objects.create(
            issue_url="https://github.com/acme/repo/issues/12", extra={"pr_open_hold": {"reason": "the owner's answer"}}
        )
        Worktree.objects.create(
            ticket=ticket, repo_path="acme/repo", branch="hand-made-fix", extra={"worktree_path": str(checkout)}
        )
        row = PendingPullRequest.objects.owe(
            repo_path=str(checkout), branch="hand-made-fix", reason=f"{HELD_MERGE_REQUEST}the owner's answer"
        )

        ask_owner_about_stuck_pr(row)

        [request] = EscalationRequest.objects.all()
        assert request.ticket == ticket
        assert request.private_context["fallback_why"] == "The merge request waits for the owner's answer."
