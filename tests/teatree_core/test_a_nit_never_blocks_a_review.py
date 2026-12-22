"""A review whose findings are only nit, note, low severity, prose or description ends merge_safe, on every path."""

from typing import ClassVar
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.agents.attempt_recorder import record_result_envelope
from teatree.agents.review_envelope_recorder import record_returned_review_envelope
from teatree.core.models import AutoReviewDispatch, PullRequest, ReviewVerdict, Rubric, Session, Task, Ticket
from teatree.core.models.self_review import SelfReview
from teatree.core.review.nit_lane import NitLaneError
from tests._routed_dispatch_kit import admit_route_fallback_loop

HEAD = "5e1f0a9c3b7d2e4f6a8c0b1d3e5f7a9c2b4d6e8f"
FACTORY_SLUG = "example-group/tooling/example-factory"
COLLEAGUE_SLUG = "souliane/teatree"
PR_ID = 2241
NON_BLOCKING_FINDINGS: list[dict[str, object]] = [
    {"severity": "minor", "kind": "nit", "summary": "name the argument", "file": "a.py", "line": 3},
    {"severity": "minor", "kind": "nit", "summary": "this is missing a blank line", "file": "a.py", "line": 5},
    {"severity": "low", "kind": "note", "summary": "the venue cannot run it"},
    {"severity": "low", "kind": "blocking", "summary": "an error message reads oddly", "file": "a.py", "line": 9},
    {"severity": "medium", "kind": "blocking", "summary": "the section is unclear", "file": "docs/guide.md", "line": 4},
    {"severity": "high", "kind": "blocking", "summary": "the description is stale", "subject": "mr_description"},
]
ANTI_VACUITY = {
    "ac_coverage": "Each acceptance criterion maps to a test in the branch.",
    "proven_tests": ["tests/test_recorder.py::test_rows"],
    "no_new_tests": False,
}


def _envelope(verdict: str, grades: list[dict[str, object]] | None = None) -> dict[str, object]:
    review_verdict: dict[str, object] = {
        "verdict": verdict,
        "reviewed_sha": HEAD,
        "reviewer_identity": "cold-reviewer-agent",
        "gh_verify_result": "green",
        "blast_class": "logic",
        "findings": [dict(row) for row in NON_BLOCKING_FINDINGS],
    }
    if grades is not None:
        review_verdict["rubric_grades"] = grades
    return {
        "summary": "Cold review of the branch.",
        "review_verdict": review_verdict,
        "review_context": {"work_item": "https://example.test/1", "documents": ["specs/a.md"], "analysis": "Compared."},
        "anti_vacuity": dict(ANTI_VACUITY),
    }


class TestANitNeverBlocksAReview:
    @pytest.mark.django_db
    @pytest.mark.parametrize("nit_follow_up", [False, True], ids=["ordinary", "nit_follow_up_ticket"])
    @pytest.mark.parametrize("verdict", ["hold", "merge_safe"])
    def test_a_pre_open_self_review_of_only_non_blocking_findings_ends_merge_safe_and_only_its_code_nits_hold_the_push(
        self, verdict: str, *, nit_follow_up: bool
    ) -> None:
        ticket = Ticket.objects.create(
            overlay="t3-teatree",
            role=Ticket.Role.AUTHOR,
            state=Ticket.State.TESTED,
            repos=["example-factory"],
            extra={"nit_follow_up": nit_follow_up},
        )
        rubric = Rubric.add_criteria(ticket, ["The review records every row of the rubric."])
        row = rubric.criteria.get()
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="reviewing")
        result = _envelope(
            verdict,
            grades=[{"ordinal": row.ordinal, "text_hash": row.text_hash, "status": "pass", "rationale": "tests/t.py"}],
        )

        assert record_returned_review_envelope(task, result, phase="reviewing") == ""

        review = SelfReview.from_result(task.pk, result)
        assert review is not None
        assert review.verdict == "merge_safe"
        assert not review.holds_on_a_blocker
        assert review.requires_new_head
        rework = review.rework_reason()
        assert "name the argument" in rework
        assert "the venue cannot run it" not in rework
        assert "the description is stale" not in rework
        assert not Task.objects.filter(ticket=ticket, phase="coding").exists()


class _PullRequestReview(TestCase):
    slug = ""
    extra: ClassVar[dict[str, object]] = {}

    def setUp(self) -> None:
        admit_route_fallback_loop()
        url = f"https://github.com/{self.slug}/pull/{PR_ID}"
        self.ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED, extra=self.extra)
        PullRequest.objects.create(ticket=self.ticket, overlay="t3-teatree", url=url, repo=self.slug, iid=str(PR_ID))
        dispatch = AutoReviewDispatch.enqueue(slug=self.slug, pr_id=PR_ID, head_sha=HEAD, pr_url=url, overlay="teatree")
        assert dispatch is not None
        self.task: Task = dispatch.task
        self.task.claim(claimed_by="headless-reviewer")

    def _review(self, verdict: str) -> None:
        with patch("teatree.core.review.nit_publish.publish_nits", side_effect=NitLaneError("forge unavailable")):
            attempt = record_result_envelope(self.task, _envelope(verdict), phase="reviewing")

        assert attempt.error == ""
        recorded = ReviewVerdict.objects.get(slug=self.slug, pr_id=PR_ID)
        assert recorded.verdict == "merge_safe"
        assert ReviewVerdict.objects.unreconciled_holds_at(slug=self.slug, pr_id=PR_ID, head_sha=HEAD) == []
        assert [row["kind"] for row in recorded.findings].count("blocking") == 0
        assert AutoReviewDispatch.objects.filter(slug=self.slug, pr_id=PR_ID).count() == 1
        assert not Task.objects.filter(ticket=self.ticket).exclude(pk=self.task.pk).exists()


class TestAColleagueReviewOfOnlyNonBlockingFindings(_PullRequestReview):
    slug = COLLEAGUE_SLUG

    def test_a_hold_ends_merge_safe(self) -> None:
        self._review("hold")

    def test_a_merge_safe_stays_merge_safe(self) -> None:
        self._review("merge_safe")


class TestAFactoryMergeRequestReviewOfOnlyNonBlockingFindings(_PullRequestReview):
    slug = FACTORY_SLUG

    def test_a_hold_ends_merge_safe(self) -> None:
        self._review("hold")

    def test_a_merge_safe_stays_merge_safe(self) -> None:
        self._review("merge_safe")


class TestANitFollowUpTicketsPullRequestReviewOfOnlyNonBlockingFindings(_PullRequestReview):
    slug = FACTORY_SLUG
    extra: ClassVar[dict[str, object]] = {"nit_follow_up": True}

    def test_a_hold_ends_merge_safe(self) -> None:
        self._review("hold")

    def test_a_merge_safe_stays_merge_safe(self) -> None:
        self._review("merge_safe")
