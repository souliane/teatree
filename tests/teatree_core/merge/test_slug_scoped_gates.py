"""The repo-slug boundary the merge gates join on, and the parity between the two merge paths.

A PR's repo slug has several resolutions across the subsystem, and every finding
pinned here is one place a join was keyed on the WRONG one — a workstream slug that
matches no PR row, or a case-sensitive match against a case-insensitive forge slug.
"""

from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.backend_protocols import CHANGED_PATHS_UNAVAILABLE
from teatree.core.merge.authorization import assert_review_verdict_gate
from teatree.core.merge.errors import MergePreconditionError
from teatree.core.merge.execution import execute_bound_merge
from teatree.core.merge.post_hook import _supersede_siblings
from teatree.core.merge.ticket_gates import assert_ticket_scoped_gates
from teatree.core.models import AutoReviewDispatch, MergeClear, PullRequest, ReviewVerdict, Rubric, Task, Ticket
from teatree.loop.scanners.pr_sweep_adapters import AutoReviewTaskDispatcher
from teatree.utils.pr_ref import PrRef
from tests.factories import MergeClearFactory, PullRequestFactory, TicketFactory, waive_rubric

_SHA = "a" * 40
_REPO = "souliane/teatree"
_GATED_REPO = "souliane/widget"
_WORKSTREAM = "merge-candidate-working-repos"

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db


class TestReviewVerdictSlugIsCaseInsensitive(TestCase):
    """A verdict recorded under a differently-cased slug still vouches for the same PR."""

    def test_verdict_recorded_under_other_casing_is_found(self) -> None:
        ReviewVerdict.record(
            pr_id=77,
            slug="Souliane/Teatree",
            reviewed_sha=_SHA,
            verdict=ReviewVerdict.Verdict.MERGE_SAFE,
            reviewer_identity="cold-reviewer",
        )
        found = list(ReviewVerdict.objects.for_pr(_REPO, 77))
        assert [verdict.slug for verdict in found] == ["Souliane/Teatree"]

    def test_merge_gate_reads_the_other_cased_verdict(self) -> None:
        ReviewVerdict.record(
            pr_id=78,
            slug="SOULIANE/TEATREE",
            reviewed_sha=_SHA,
            verdict=ReviewVerdict.Verdict.MERGE_SAFE,
            reviewer_identity="cold-reviewer",
        )
        assert_review_verdict_gate(slug=_REPO, pr_id=78, head_sha=_SHA)


class TestClearAdoptsItsTicketByRepoSlug(TestCase):
    """A ticketless CLEAR's workstream slug matches no PR row — the caller supplies the repo."""

    @staticmethod
    def _open_request(pr_id: int) -> PullRequest:
        return PullRequestFactory(
            repo=_REPO, iid=str(pr_id), url=f"https://gitlab.com/{_REPO}/-/merge_requests/{pr_id}"
        )

    def test_workstream_slug_alone_adopts_nothing(self) -> None:
        self._open_request(4242)
        clear = MergeClearFactory(ticket=None, slug=_WORKSTREAM, pr_id=4242)
        assert clear.adopt_owning_ticket() is None

    def test_repo_slug_adopts_the_prs_ticket(self) -> None:
        pr = self._open_request(4243)
        clear = MergeClearFactory(ticket=None, slug=_WORKSTREAM, pr_id=4243)
        assert clear.adopt_owning_ticket(_REPO) == pr.ticket
        clear.refresh_from_db()
        assert clear.ticket == pr.ticket

    def test_landed_merge_records_the_pr_under_the_repo_slug(self) -> None:
        pr = self._open_request(4244)
        clear = MergeClearFactory(ticket=None, slug=_WORKSTREAM, pr_id=4244)
        assert clear.record_merged_pull_request(_REPO) == pr.ticket
        pr.refresh_from_db()
        assert pr.state == PullRequest.State.MERGED


class TestSiblingSupersedeIsRepoScoped(TestCase):
    """A workstream slug is shared across repos, so it can never scope the §15 supersede."""

    _issue = 0

    def _clear_for(self, *, repo: str, pr_id: int) -> "MergeClear":
        """A ticketless-shaped CLEAR whose repo is knowable only through its ticket's issue URL."""
        TestSiblingSupersedeIsRepoScoped._issue += 1
        ticket = TicketFactory(issue_url=f"https://github.com/{repo}/issues/{self._issue}")
        return MergeClearFactory.create(ticket=ticket, slug=_WORKSTREAM, pr_id=pr_id)

    def test_another_repos_live_clear_survives(self) -> None:
        merged = self._clear_for(repo=_REPO, pr_id=42)
        other = self._clear_for(repo="souliane/other-repo", pr_id=42)
        merged.consumed_at = merged.issued_at
        merged.save(update_fields=["consumed_at"])

        _supersede_siblings(merged, repo_slug=_REPO)

        other.refresh_from_db()
        assert other.consumed_at is None

    def test_same_repos_stale_sibling_is_consumed(self) -> None:
        merged = self._clear_for(repo=_REPO, pr_id=43)
        stale = self._clear_for(repo=_REPO, pr_id=43)
        merged.consumed_at = merged.issued_at
        merged.save(update_fields=["consumed_at"])

        _supersede_siblings(merged, repo_slug=_REPO)

        stale.refresh_from_db()
        assert stale.consumed_at == merged.consumed_at

    def test_owner_repo_slug_supersedes_without_a_merge_time_repo(self) -> None:
        merged = MergeClearFactory(slug=_REPO, pr_id=44)
        stale = MergeClearFactory(slug="Souliane/Teatree", pr_id=44)
        merged.consumed_at = merged.issued_at
        merged.save(update_fields=["consumed_at"])

        _supersede_siblings(merged, repo_slug="")

        stale.refresh_from_db()
        assert stale.consumed_at == merged.consumed_at

    def test_unknown_merge_time_repo_supersedes_nothing(self) -> None:
        merged = self._clear_for(repo=_REPO, pr_id=45)
        sibling = self._clear_for(repo=_REPO, pr_id=45)
        merged.consumed_at = merged.issued_at
        merged.save(update_fields=["consumed_at"])

        _supersede_siblings(merged, repo_slug="")

        sibling.refresh_from_db()
        assert sibling.consumed_at is None


class TestTicketScopedGatesAtTheSharedChokepoint(TestCase):
    """Both merge paths cross ``execute_bound_merge``; the ticket-scoped gates must run there."""

    def test_a_pr_no_ticket_owns_is_outside_the_rubric_gate(self) -> None:
        """An unowned PR has no ticket evidence to grade."""
        assert_ticket_scoped_gates(PrRef(_REPO, 9001), head_sha=_SHA)

    def test_ticketless_own_pr_is_queued_for_review_without_adoption(self) -> None:
        armed = AutoReviewTaskDispatcher().enqueue(
            slug=_REPO,
            pr_id=9001,
            head_sha=_SHA,
            pr_url=f"https://github.com/{_REPO}/pull/9001",
            overlay="t3-teatree",
        )
        assert armed
        assert AutoReviewDispatch.objects.filter(slug=_REPO, pr_id=9001, head_sha=_SHA).exists()
        assert Ticket.objects.count() == 1
        assert Ticket.objects.get().role == Ticket.Role.REVIEWER
        assert PullRequest.objects.owning_ticket(slug=_REPO, pr_id=9001) is None
        assert_ticket_scoped_gates(PrRef(_REPO, 9001), head_sha=_SHA)

    def test_an_ungraded_pr_outside_the_rubric_gate_is_logged(self) -> None:
        with self.assertLogs("teatree.core.merge.ticket_gates", level="WARNING") as logs:
            assert_ticket_scoped_gates(PrRef(_REPO, 9005), head_sha=_SHA)
        assert any("9005" in line and "ticket-scoped gates" in line for line in logs.output)

    def test_the_ledger_ticket_is_graded_when_the_clear_carries_none(self) -> None:
        """A ticketless CLEAR is a no-op on the keystone path, so the chokepoint must grade by the ledger."""
        ticket = TicketFactory()
        PullRequestFactory(ticket=ticket, repo=_REPO, iid="9006")
        MergeClearFactory(slug=_REPO, pr_id=9006, ticket=None)
        with pytest.raises(MergePreconditionError, match=f"ticket {ticket.pk}"):
            assert_ticket_scoped_gates(PrRef(_REPO, 9006), head_sha=_SHA)

    def test_resolved_ticket_without_an_attestation_is_refused(self) -> None:
        ticket = TicketFactory()
        PullRequestFactory(ticket=ticket, repo=_REPO, iid="9003")
        with (
            pytest.raises(MergePreconditionError, match="anti-vacuity attestation"),
        ):
            assert_ticket_scoped_gates(PrRef(_REPO, 9003), head_sha=_SHA)

    def test_attestation_on_clear_ticket_covers_the_pr_ledger_ticket(self) -> None:
        ledger_ticket = TicketFactory()
        waive_rubric(ledger_ticket)
        clear_ticket = TicketFactory()
        PullRequestFactory(ticket=ledger_ticket, repo=_REPO, iid="9003")
        MergeClearFactory(slug=_REPO, pr_id=9003, ticket=clear_ticket)
        clear_ticket.record_anti_vacuity_attestation(
            _SHA, "Every acceptance criterion maps to the changed code", ["tests/test_bug.py::test_bug"]
        )

        assert_ticket_scoped_gates(PrRef(_REPO, 9003), head_sha=_SHA)

    def test_an_ungraded_rubric_refusal_queues_one_grading_review_for_the_head(self) -> None:
        ticket = TicketFactory(role=Ticket.Role.AUTHOR, state=Ticket.State.REVIEW_REQUESTED)
        Rubric.add_criteria(ticket, ["the export endpoint returns 404 for an unknown order id"])
        PullRequestFactory(ticket=ticket, repo=_REPO, iid="10", url=f"https://github.com/{_REPO}/pull/10")
        ticket.record_anti_vacuity_attestation(
            _SHA, "Every acceptance criterion maps to the changed code", ["tests/test_bug.py::test_bug"]
        )

        for _ in range(2):
            with pytest.raises(MergePreconditionError, match="ungraded"):
                assert_ticket_scoped_gates(PrRef(_REPO, 10), head_sha=_SHA)

        queued = Task.objects.filter(ticket=ticket, phase="reviewing")
        assert queued.count() == 1
        assert queued.get().execution_reason.startswith(f"rubric-grading:{_REPO}#10@{_SHA}:")
        assert f"https://github.com/{_REPO}/pull/10" in queued.get().execution_reason

    def test_a_forge_diff_that_names_no_file_is_unread_not_a_change_without_e2e(self) -> None:
        ticket = TicketFactory()
        PullRequestFactory(ticket=ticket, repo=_GATED_REPO, iid="142")
        for answer in ([], [CHANGED_PATHS_UNAVAILABLE]):
            with (
                self.subTest(answer=answer),
                patch("teatree.core.merge.ticket_gates.can_act", return_value=False),
                pytest.raises(MergePreconditionError, match=r"changed files of ticket .* could not be read"),
            ):
                assert_ticket_scoped_gates(
                    PrRef(_GATED_REPO, 142), head_sha=_SHA, read_diff=lambda answer=answer: answer
                )

    def test_attestation_on_another_pr_does_not_cover_this_one(self) -> None:
        ledger_ticket = TicketFactory()
        other_ticket = TicketFactory()
        PullRequestFactory(ticket=ledger_ticket, repo=_REPO, iid="9003")
        PullRequestFactory(ticket=other_ticket, repo=_REPO, iid="9004")
        other_ticket.record_anti_vacuity_attestation(
            _SHA, "Every acceptance criterion maps to the changed code", ["tests/test_bug.py::test_bug"]
        )

        with pytest.raises(MergePreconditionError, match="anti-vacuity attestation"):
            assert_ticket_scoped_gates(PrRef(_REPO, 9003), head_sha=_SHA)

    def test_bound_merge_runs_the_ticket_scoped_gates(self) -> None:
        """The solo-overlay bypass reaches the forge with no CLEAR — the gate must still fire.

        The refusal is matched on the ATTESTATION message, not merely on the error type:
        the not-draft and CI floors below also refuse on an unreachable forge, so a
        type-only assertion would pass with this gate deleted.
        """
        ticket = TicketFactory()
        PullRequestFactory(ticket=ticket, repo=_REPO, iid="9004")
        with (
            patch("teatree.core.merge.execution.assert_merge_provenance_trusted"),
            patch("teatree.core.merge.execution.assert_review_verdict_gate"),
            patch("teatree.core.merge.execution.assert_no_active_review_lock"),
            patch("teatree.core.gates.merge_quality_gate.assert_merge_quality_verdict"),
            pytest.raises(MergePreconditionError, match="anti-vacuity attestation"),
        ):
            execute_bound_merge(ref=PrRef(slug=_REPO, pr_id=9004), expected_head_oid=_SHA)
