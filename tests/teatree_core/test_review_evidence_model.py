"""``ReviewEvidence`` guarded factory + gate-lookup manager."""

from unittest.mock import patch

import pytest

from teatree.core.models import Ticket
from teatree.core.models.review_evidence import ReviewEvidence, ReviewEvidenceError

_SHA = "a" * 40
_SHA2 = "b" * 40


def _heads(repos: list[str], sha: str = _SHA) -> dict[str, str]:
    return dict.fromkeys(repos, sha)


@pytest.fixture
def ticket(db) -> Ticket:
    return Ticket.objects.create(overlay="t3-teatree", issue_url="https://x/1", repos=["org/a", "org/b"])


class TestRecordValidation:
    @pytest.mark.parametrize("repos", [[], ["org/a"]])
    def test_insufficient_repos_reject_before_overlay_lookup(self, ticket: Ticket, repos: list[str]) -> None:
        with (
            patch("teatree.core.overlay_loader.get_overlay_for_ticket", side_effect=RuntimeError("unavailable")),
            pytest.raises(ReviewEvidenceError, match="≥ 2 distinct repos"),
        ):
            ReviewEvidence.record(
                ticket=ticket,
                kind=ReviewEvidence.Kind.INTEGRATION_REVIEW,
                reviewer_identity="cold-reviewer",
                verdict="ok",
                head_sha=_SHA,
                repos=repos,
                reviewed_heads=_heads(repos),
            )

    def test_cold_review_does_not_read_project_path_mapping(self, ticket: Ticket) -> None:
        with patch("teatree.core.overlay_loader.get_overlay_for_ticket", side_effect=RuntimeError("unavailable")):
            row = ReviewEvidence.record(
                ticket=ticket,
                kind=ReviewEvidence.Kind.COLD_REVIEW,
                reviewer_identity="cold-reviewer",
                verdict="ok",
                head_sha=_SHA,
                repos=["teatree", "souliane/teatree"],
            )
        assert row.repos == ["teatree", "souliane/teatree"]

    def test_integration_review_rejects_two_spellings_of_one_project(self, ticket: Ticket) -> None:
        with pytest.raises(ReviewEvidenceError, match="≥ 2 distinct repos"):
            ReviewEvidence.record(
                ticket=ticket,
                kind=ReviewEvidence.Kind.INTEGRATION_REVIEW,
                reviewer_identity="cold-reviewer",
                verdict="ok",
                head_sha=_SHA,
                repos=["teatree", "souliane/teatree"],
                reviewed_heads=_heads(["teatree", "souliane/teatree"]),
            )
        assert ReviewEvidence.objects.for_ticket(ticket).count() == 0

    def test_records_a_cold_review_row(self, ticket: Ticket) -> None:
        row = ReviewEvidence.record(
            ticket=ticket,
            kind=ReviewEvidence.Kind.COLD_REVIEW,
            reviewer_identity="reviewer-bob",
            verdict="merge_safe",
            head_sha=_SHA,
        )
        assert row.pk is not None
        assert row.kind == ReviewEvidence.Kind.COLD_REVIEW
        assert row.head_sha == _SHA

    def test_records_an_integration_review_covering_two_repos(self, ticket: Ticket) -> None:
        row = ReviewEvidence.record(
            ticket=ticket,
            kind=ReviewEvidence.Kind.INTEGRATION_REVIEW,
            reviewer_identity="reviewer-bob",
            verdict="pass",
            head_sha=_SHA,
            repos=["org/a", "org/b"],
            reviewed_heads=_heads(["org/a", "org/b"]),
        )
        assert row.kind == ReviewEvidence.Kind.INTEGRATION_REVIEW
        assert set(row.repos) == {"org/a", "org/b"}

    def test_unknown_kind_rejected(self, ticket: Ticket) -> None:
        with pytest.raises(ReviewEvidenceError, match="Unknown kind"):
            ReviewEvidence.record(
                ticket=ticket, kind="bogus", reviewer_identity="cold-reviewer", verdict="ok", head_sha=_SHA
            )

    def test_blank_verdict_rejected(self, ticket: Ticket) -> None:
        with pytest.raises(ReviewEvidenceError, match="verdict is required"):
            ReviewEvidence.record(
                ticket=ticket,
                kind=ReviewEvidence.Kind.COLD_REVIEW,
                reviewer_identity="cold-reviewer",
                verdict="   ",
                head_sha=_SHA,
            )

    def test_maker_role_reviewer_rejected(self, ticket: Ticket) -> None:
        with pytest.raises(ReviewEvidenceError, match="maker/coding-agent/loop"):
            ReviewEvidence.record(
                ticket=ticket,
                kind=ReviewEvidence.Kind.COLD_REVIEW,
                reviewer_identity="merge-loop",
                verdict="ok",
                head_sha=_SHA,
            )

    def test_short_sha_rejected(self, ticket: Ticket) -> None:
        with pytest.raises(ReviewEvidenceError, match="full 40-char"):
            ReviewEvidence.record(
                ticket=ticket,
                kind=ReviewEvidence.Kind.COLD_REVIEW,
                reviewer_identity="cold-reviewer",
                verdict="ok",
                head_sha="abc123",
            )

    def test_integration_review_needs_two_repos(self, ticket: Ticket) -> None:
        with pytest.raises(ReviewEvidenceError, match="≥ 2 distinct repos"):
            ReviewEvidence.record(
                ticket=ticket,
                kind=ReviewEvidence.Kind.INTEGRATION_REVIEW,
                reviewer_identity="cold-reviewer",
                verdict="ok",
                head_sha=_SHA,
                repos=["org/a"],
                reviewed_heads=_heads(["org/a"]),
            )

    def test_no_row_written_on_rejection(self, ticket: Ticket) -> None:
        with pytest.raises(ReviewEvidenceError):
            ReviewEvidence.record(
                ticket=ticket, kind="bogus", reviewer_identity="cold-reviewer", verdict="ok", head_sha=_SHA
            )
        assert ReviewEvidence.objects.for_ticket(ticket).count() == 0


class TestManagerLookups:
    def test_empty_coverage_needs_no_overlay_lookup(self, ticket: Ticket) -> None:
        with patch("teatree.core.overlay_loader.get_overlay_for_ticket", side_effect=RuntimeError("unavailable")):
            assert ReviewEvidence.objects.has_integration_review_covering(ticket, [], current_heads=_heads([])) is True

    @pytest.mark.parametrize(
        ("recorded", "required"),
        [
            (["teatree", "org/b"], ["souliane/teatree", "org/b"]),
            (["souliane/teatree", "org/b"], ["teatree", "org/b"]),
        ],
    )
    def test_integration_review_covers_declared_project_both_directions(
        self, ticket: Ticket, recorded: list[str], required: list[str]
    ) -> None:
        ReviewEvidence.record(
            ticket=ticket,
            kind=ReviewEvidence.Kind.INTEGRATION_REVIEW,
            reviewer_identity="cold-reviewer",
            verdict="pass",
            head_sha=_SHA,
            repos=recorded,
            reviewed_heads=_heads(recorded),
        )
        assert (
            ReviewEvidence.objects.has_integration_review_covering(ticket, required, current_heads=_heads(required))
            is True
        )

    def test_has_cold_review_false_then_true(self, ticket: Ticket) -> None:
        assert ReviewEvidence.objects.has_cold_review(ticket) is False
        ReviewEvidence.record(
            ticket=ticket,
            kind=ReviewEvidence.Kind.COLD_REVIEW,
            reviewer_identity="cold-reviewer",
            verdict="pass",
            head_sha=_SHA,
        )
        assert ReviewEvidence.objects.has_cold_review(ticket) is True

    def test_integration_review_must_cover_all_repos(self, ticket: Ticket) -> None:
        ReviewEvidence.record(
            ticket=ticket,
            kind=ReviewEvidence.Kind.INTEGRATION_REVIEW,
            reviewer_identity="cold-reviewer",
            verdict="pass",
            head_sha=_SHA,
            repos=["org/a", "org/b"],
            reviewed_heads=_heads(["org/a", "org/b"]),
        )
        assert (
            ReviewEvidence.objects.has_integration_review_covering(
                ticket, ["org/a", "org/b"], current_heads=_heads(["org/a", "org/b"])
            )
            is True
        )
        # A review that covered only a subset does not cover a superset changeset.
        assert (
            ReviewEvidence.objects.has_integration_review_covering(
                ticket, ["org/a", "org/c"], current_heads=_heads(["org/a", "org/c"])
            )
            is False
        )

    def test_partial_integration_review_does_not_cover(self, ticket: Ticket) -> None:
        ReviewEvidence.record(
            ticket=ticket,
            kind=ReviewEvidence.Kind.INTEGRATION_REVIEW,
            reviewer_identity="cold-reviewer",
            verdict="pass",
            head_sha=_SHA2,
            repos=["org/a", "org/b"],
            reviewed_heads=_heads(["org/a", "org/b"]),
        )
        assert (
            ReviewEvidence.objects.has_integration_review_covering(
                ticket, ["org/a", "org/b", "org/c"], current_heads=_heads(["org/a", "org/b", "org/c"])
            )
            is False
        )

    def test_empty_required_repos_trivially_covered(self, ticket: Ticket) -> None:
        assert ReviewEvidence.objects.has_integration_review_covering(ticket, [], current_heads=_heads([])) is True

    def test_a_hold_integration_review_is_not_coverage(self, ticket: Ticket) -> None:
        ReviewEvidence.record(
            ticket=ticket,
            kind=ReviewEvidence.Kind.INTEGRATION_REVIEW,
            reviewer_identity="cold-reviewer",
            verdict="hold",
            head_sha=_SHA,
            repos=["org/a", "org/b"],
            reviewed_heads=_heads(["org/a", "org/b"]),
        )
        assert (
            ReviewEvidence.objects.has_integration_review_covering(
                ticket, ["org/a", "org/b"], current_heads=_heads(["org/a", "org/b"])
            )
            is False
        )

    def test_a_later_clearing_review_supersedes_the_hold(self, ticket: Ticket) -> None:
        for verdict, sha in (("hold", _SHA), ("pass", _SHA2)):
            ReviewEvidence.record(
                ticket=ticket,
                kind=ReviewEvidence.Kind.INTEGRATION_REVIEW,
                reviewer_identity="cold-reviewer",
                verdict=verdict,
                head_sha=sha,
                repos=["org/a", "org/b"],
                reviewed_heads=_heads(["org/a", "org/b"]),
            )
        assert (
            ReviewEvidence.objects.has_integration_review_covering(
                ticket, ["org/a", "org/b"], current_heads=_heads(["org/a", "org/b"])
            )
            is True
        )


class TestTheNewestIntegrationReviewGoverns:
    def _review(self, ticket: Ticket, verdict: str, heads: dict[str, str] | None = None) -> None:
        ReviewEvidence.record(
            ticket=ticket,
            kind=ReviewEvidence.Kind.INTEGRATION_REVIEW,
            reviewer_identity="cold-reviewer",
            verdict=verdict,
            head_sha=_SHA,
            repos=["org/a", "org/b"],
            reviewed_heads=heads or _heads(["org/a", "org/b"]),
        )

    def test_a_later_hold_withdraws_the_earlier_pass(self, ticket: Ticket) -> None:
        self._review(ticket, "pass")
        self._review(ticket, "hold")

        assert (
            ReviewEvidence.objects.has_integration_review_covering(
                ticket, ["org/a", "org/b"], current_heads=_heads(["org/a", "org/b"])
            )
            is False
        )

    def test_a_verdict_that_is_not_a_pass_is_no_coverage(self, ticket: Ticket) -> None:
        self._review(ticket, "ok")

        assert (
            ReviewEvidence.objects.has_integration_review_covering(
                ticket, ["org/a", "org/b"], current_heads=_heads(["org/a", "org/b"])
            )
            is False
        )

    def test_a_new_commit_in_either_repository_needs_a_new_review(self, ticket: Ticket) -> None:
        self._review(ticket, "pass", {"org/a": _SHA, "org/b": _SHA2})
        covering = ReviewEvidence.objects.has_integration_review_covering

        assert covering(ticket, ["org/a", "org/b"], current_heads={"org/a": _SHA, "org/b": _SHA2}) is True
        assert covering(ticket, ["org/a", "org/b"], current_heads={"org/a": _SHA, "org/b": "c" * 40}) is False
        assert covering(ticket, ["org/a", "org/b"], current_heads={"org/a": _SHA}) is False

    def test_a_review_that_names_no_head_for_a_repo_is_refused(self, ticket: Ticket) -> None:
        with pytest.raises(ReviewEvidenceError, match="none for org/b"):
            self._review(ticket, "pass", {"org/a": _SHA})
