"""A self-review returned before the MR opens is checked and normalised like the review the merge will read."""

from typing import ClassVar

from django.test import TestCase
from django.utils import timezone

from teatree.agents.review_envelope_recorder import record_returned_review_envelope
from teatree.core.models import Rubric, Session, Task, TaskAttempt, Ticket
from teatree.core.models.self_review import SelfReview

HEAD = "5e1f0a9c3b7d2e4f6a8c0b1d3e5f7a9c2b4d6e8f"
CRITERION = "The pre-open review records every row of the rubric before the MR opens."
_ANTI_VACUITY = {
    "ac_coverage": "Each acceptance criterion maps to a test in the branch.",
    "proven_tests": ["tests/test_recorder.py::test_rows"],
    "no_new_tests": False,
}


class _PreOpenReview(TestCase):
    repos: ClassVar[list[str]] = ["example-factory"]

    def setUp(self) -> None:
        self.ticket = Ticket.objects.create(
            overlay="t3-teatree",
            role=Ticket.Role.AUTHOR,
            state=Ticket.State.TESTED,
            issue_url="https://gitlab.com/example-group/tooling/example-factory/-/work_items/50",
            repos=self.repos,
        )
        self.rubric = Rubric.add_criteria(self.ticket, [CRITERION])
        self.row = self.rubric.criteria.get()
        self.task = Task.objects.create(
            ticket=self.ticket, session=Session.objects.create(ticket=self.ticket), phase="reviewing"
        )

    def _grade(self, status: str = "pass") -> list[dict[str, object]]:
        return [
            {"ordinal": self.row.ordinal, "text_hash": self.row.text_hash, "status": status, "rationale": "tests/t.py"}
        ]

    def _result(self, verdict: str, *findings: dict[str, object], grades: bool = True, status: str = "pass") -> dict:
        envelope: dict[str, object] = {
            "verdict": verdict,
            "reviewed_sha": HEAD,
            "reviewer_identity": "cold-reviewer-pre-open",
            "findings": list(findings),
            "gh_verify_result": "pending",
        }
        if grades:
            envelope["rubric_grades"] = self._grade(status)
        return {"review_verdict": envelope, "anti_vacuity": dict(_ANTI_VACUITY)}

    def _record(self, result: dict) -> str:
        return record_returned_review_envelope(self.task, result, phase="reviewing")


class TestThePreOpenReviewOwesEveryRubricRowAtRunTime(_PreOpenReview):
    def test_a_merge_safe_self_review_leaving_a_row_ungraded_is_refused_while_the_reviewer_can_correct_it(self) -> None:
        refusal = self._record(self._result("merge_safe", grades=False))

        assert "ungraded" in refusal
        assert f"#{self.row.ordinal}" in refusal

    def test_a_fully_graded_self_review_is_accepted_and_keeps_its_grades_on_the_attempt_result(self) -> None:
        result = self._result("merge_safe")

        assert self._record(result) == ""

        assert result["review_verdict"]["rubric_grades"] == self._grade()

    def test_a_merge_safe_self_review_that_grades_a_row_fail_is_stored_as_a_hold(self) -> None:
        result = self._result("merge_safe", status="fail")

        assert self._record(result) == ""

        assert result["review_verdict"]["verdict"] == "hold"
        assert [row["kind"] for row in result["review_verdict"]["findings"]] == ["blocking"]

    def test_a_held_self_review_of_a_ticket_in_two_repos_owes_no_integration_review(self) -> None:
        Ticket.objects.filter(pk=self.ticket.pk).update(repos=["example-factory", "billingapi"])
        self.task.refresh_from_db()
        result = self._result("merge_safe", status="fail")

        assert self._record(result) == ""

        assert result["review_verdict"]["verdict"] == "hold"

    def test_a_merge_safe_self_review_of_a_ticket_in_two_repos_must_name_both_in_its_integration_review(self) -> None:
        Ticket.objects.filter(pk=self.ticket.pk).update(repos=["example-factory", "billingapi"])
        self.task.refresh_from_db()
        result = self._result("merge_safe")

        assert "integration_review.repos" in self._record(result)

        result["integration_review"] = {"repos": ["example-factory", "billingapi"]}
        verdict = result["review_verdict"]
        assert isinstance(verdict, dict)
        verdict["reviewed_heads"] = dict.fromkeys(["example-factory", "billingapi"], "5" * 40)
        assert self._record(result) == ""


class TestThePreOpenVerdictIsTheNormalisedOne(_PreOpenReview):
    def test_a_hold_with_only_nits_is_stored_as_merge_safe(self) -> None:
        result = self._result(
            "hold", {"severity": "nit", "kind": "nit", "summary": "name the argument", "file": "a.py"}
        )

        assert self._record(result) == ""

        assert result["review_verdict"]["verdict"] == "merge_safe"

    def test_a_hold_with_only_a_note_is_stored_as_merge_safe(self) -> None:
        result = self._result("hold", {"severity": "low", "kind": "note", "summary": "the venue cannot run it"})

        assert self._record(result) == ""

        assert result["review_verdict"]["verdict"] == "merge_safe"

    def test_a_finding_that_only_says_no_merge_request_exists_is_dropped_and_the_hold_lifts(self) -> None:
        result = self._result("hold", {"severity": "high", "summary": "No merge request exists yet."})

        assert self._record(result) == ""

        assert result["review_verdict"]["verdict"] == "merge_safe"
        assert result["review_verdict"]["findings"] == []

    def test_a_real_blocker_keeps_the_hold(self) -> None:
        result = self._result(
            "hold", {"severity": "high", "kind": "blocking", "summary": "wrong result", "file": "a.py"}
        )

        assert self._record(result) == ""

        assert result["review_verdict"]["verdict"] == "hold"

    def test_a_blocking_finding_about_the_description_never_holds_a_merge_safe_review(self) -> None:
        about_the_description = {
            "severity": "high",
            "kind": "blocking",
            "summary": "stale",
            "subject": "mr_description",
        }
        result = self._result("merge_safe", about_the_description)

        assert self._record(result) == ""

        assert result["review_verdict"]["verdict"] == "merge_safe"


class TestACodeNitIsFixedBeforeThePush(_PreOpenReview):
    repos: ClassVar[list[str]] = []

    def test_a_nit_only_merge_safe_review_of_a_repo_less_ticket_stays_merge_safe_and_its_code_nit_holds_the_push(
        self,
    ) -> None:
        result = self._result("merge_safe", {"severity": "nit", "kind": "nit", "summary": "name it", "file": "a.py"})

        assert self._record(result) == ""
        TaskAttempt.objects.create(task=self.task, ended_at=timezone.now(), exit_code=0, result=result)
        Task.objects.filter(pk=self.task.pk).update(status=Task.Status.COMPLETED)

        review = SelfReview.latest_for(self.ticket)
        assert review is not None
        assert review.verdict == "merge_safe"
        held = SelfReview.open_hold_for(self.ticket)
        assert held is not None
        assert not held.holds_on_a_blocker
        assert "name it" in held.rework_reason()
        assert not Task.objects.filter(ticket=self.ticket, phase="coding").exists()
