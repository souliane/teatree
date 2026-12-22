"""Cross-repo integration-review DoD gate on ``mark_delivered``.

The pure helpers are exercised directly; the FSM wiring is exercised through
``Ticket.mark_delivered`` so a ≥2-repo ticket cannot reach DELIVERED without an
integration-review artifact, while a single-repo ticket (and a covered ≥2-repo
ticket) can. The gate is unconditional; the
gate's ``get_effective_settings``.
"""

from unittest.mock import patch

import pytest

from teatree.core.gates.integration_review_gate import IntegrationReviewError, check_integration_review, distinct_repos
from teatree.core.models import ReviewEvidence, Ticket
from tests.factories import MergeAuditFactory, waive_rubric

_SHA = "a" * 40


def _ticket(db, repos: list[str], **extra: object) -> Ticket:
    return Ticket.objects.create(
        overlay="t3-teatree", state=Ticket.State.RETRO_RECORDED, repos=repos, extra=dict(extra)
    )


def _integration_evidence(ticket: Ticket, repos: list[str]) -> ReviewEvidence:
    return ReviewEvidence.record(
        ticket=ticket,
        kind=ReviewEvidence.Kind.INTEGRATION_REVIEW,
        reviewer_identity="reviewer-bob",
        verdict="pass",
        head_sha=_SHA,
        repos=repos,
        reviewed_heads=dict.fromkeys(repos, _SHA),
    )


def _merged_at(ticket: Ticket, heads: dict[str, str]) -> None:
    for slug, head in heads.items():
        MergeAuditFactory(clear__ticket=ticket, clear__slug=slug, clear__reviewed_sha=head)


class TestPureHelpers:
    def test_empty_repos_need_no_overlay_lookup(self, db) -> None:
        ticket = _ticket(db, [])
        with patch("teatree.core.overlay_loader.get_overlay_for_ticket", side_effect=RuntimeError("unavailable")):
            assert distinct_repos(ticket) == []

    def test_distinct_repos_dedups_and_strips(self, db) -> None:
        t = _ticket(db, ["org/a", " org/a ", "org/b", ""])
        assert distinct_repos(t) == ["org/a", "org/b"]

    @pytest.mark.parametrize(
        ("repos", "expected"),
        [
            (["teatree", "souliane/teatree"], ["teatree"]),
            (["souliane/teatree", "teatree"], ["souliane/teatree"]),
            ([" teatree ", "", "souliane/teatree", "  "], ["teatree"]),
            (["teatree", "other/teatree"], ["teatree", "other/teatree"]),
            (["unknown", "acme/unknown"], ["unknown", "acme/unknown"]),
        ],
    )
    def test_declared_project_identity_preserves_first_spelling(
        self, db, repos: list[str], expected: list[str]
    ) -> None:
        assert distinct_repos(_ticket(db, repos)) == expected

    def test_unresolved_overlay_keeps_raw_repo_identity(self, db) -> None:
        ticket = Ticket.objects.create(overlay="unregistered", repos=["teatree", "souliane/teatree"])
        assert distinct_repos(ticket) == ["teatree", "souliane/teatree"]


class TestGateFunction:
    def test_single_repo_never_fires(self, db) -> None:
        t = _ticket(db, ["org/a"])
        check_integration_review(t)  # no raise

    def test_two_repos_without_review_refused(self, db) -> None:
        t = _ticket(db, ["org/a", "org/b"])
        with pytest.raises(IntegrationReviewError, match="integration review"):
            check_integration_review(t)

    def test_two_repos_with_covering_review_allowed(self, db) -> None:
        t = _ticket(db, ["org/a", "org/b"])
        _integration_evidence(t, ["org/a", "org/b"])
        _merged_at(t, {"org/a": _SHA, "org/b": _SHA})
        check_integration_review(t)  # no raise

    def test_partial_review_still_refused(self, db) -> None:
        t = _ticket(db, ["org/a", "org/b", "org/c"])
        _integration_evidence(t, ["org/a", "org/b"])
        with pytest.raises(IntegrationReviewError):
            check_integration_review(t)

    def test_override_allows(self, db) -> None:
        t = _ticket(db, ["org/a", "org/b"], integration_review_override={"reason": "hotfix, coordinated manually"})
        check_integration_review(t)  # no raise

    def test_refusal_uses_real_record_evidence_flag(self, db) -> None:
        # The remediation must hand a command the CLI accepts: `record-evidence`
        # takes `--repos <a,b>` comma-separated (management/commands/review.py),
        # NOT a repeated `--repo <r>` per repo.
        t = _ticket(db, ["org/a", "org/b"])
        with pytest.raises(IntegrationReviewError) as excinfo:
            check_integration_review(t)
        msg = str(excinfo.value)
        assert "--repos org/a,org/b" in msg
        assert "--repo org/a --repo org/b" not in msg


class TestFsmWiring:
    def test_two_spellings_of_one_project_deliver_without_integration_review(self, db) -> None:
        t = _ticket(db, ["teatree", "souliane/teatree"])
        waive_rubric(t)
        MergeAuditFactory(clear__ticket=t)
        t.mark_delivered()
        t.save()
        t.refresh_from_db()
        assert t.state == Ticket.State.DELIVERED

    def test_same_basename_in_different_namespace_still_requires_review(self, db) -> None:
        t = _ticket(db, ["teatree", "other/teatree"])
        waive_rubric(t)
        with pytest.raises(IntegrationReviewError):
            t.mark_delivered()
        t.refresh_from_db()
        assert t.state == Ticket.State.RETRO_RECORDED

    def test_two_repo_ticket_cannot_deliver_without_review(self, db) -> None:
        t = _ticket(db, ["org/a", "org/b"])
        waive_rubric(t)
        with pytest.raises(IntegrationReviewError):
            t.mark_delivered()
        t.refresh_from_db()
        assert t.state == Ticket.State.RETRO_RECORDED

    def test_two_repo_ticket_delivers_with_review(self, db) -> None:
        t = _ticket(db, ["org/a", "org/b"])
        _integration_evidence(t, ["org/a", "org/b"])
        waive_rubric(t)
        _merged_at(t, {"org/a": _SHA, "org/b": _SHA})
        t.mark_delivered()
        t.save()
        t.refresh_from_db()
        assert t.state == Ticket.State.DELIVERED

    def test_a_later_hold_keeps_a_two_repo_ticket_from_delivering(self, db) -> None:
        t = _ticket(db, ["org/a", "org/b"])
        _integration_evidence(t, ["org/a", "org/b"])
        ReviewEvidence.record(
            ticket=t,
            kind=ReviewEvidence.Kind.INTEGRATION_REVIEW,
            reviewer_identity="reviewer-bob",
            verdict="hold",
            head_sha=_SHA,
            repos=["org/a", "org/b"],
            reviewed_heads=dict.fromkeys(["org/a", "org/b"], _SHA),
        )
        waive_rubric(t)
        MergeAuditFactory(clear__ticket=t)

        with pytest.raises(IntegrationReviewError):
            t.mark_delivered()

    def test_a_repo_that_merged_at_a_head_the_review_did_not_see_keeps_the_ticket_from_delivering(self, db) -> None:
        t = _ticket(db, ["org/a", "org/b"])
        _integration_evidence(t, ["org/a", "org/b"])
        waive_rubric(t)
        _merged_at(t, {"org/a": _SHA, "org/b": "c" * 40})

        with pytest.raises(IntegrationReviewError):
            t.mark_delivered()

    def test_a_merge_cleared_under_a_workstream_name_counts_for_the_repo_its_audit_names(self, db) -> None:
        t = _ticket(db, ["org/a", "org/b"])
        _integration_evidence(t, ["org/a", "org/b"])
        waive_rubric(t)
        MergeAuditFactory(clear__ticket=t, clear__slug="org/a", clear__reviewed_sha=_SHA)
        MergeAuditFactory(
            clear__ticket=t, clear__slug="widgets-workstream", clear__reviewed_sha=_SHA, repo_slug="org/b"
        )

        t.mark_delivered()
        t.save()

        t.refresh_from_db()
        assert t.state == Ticket.State.DELIVERED

    def test_single_repo_ticket_delivers_normally(self, db) -> None:
        # The normal single-repo flow is never blocked.
        t = _ticket(db, ["org/a"])
        waive_rubric(t)
        MergeAuditFactory(clear__ticket=t)
        t.mark_delivered()
        t.save()
        t.refresh_from_db()
        assert t.state == Ticket.State.DELIVERED
