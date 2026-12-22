from django.test import TestCase

from teatree.agents.review_rubric_recorder import ReviewGrading, rubric_coverage_error
from teatree.core.models import Rubric, RubricCriterion, Ticket
from teatree.core.models.rubric_grading_rules import GradingScope


class TestReviewGrading(TestCase):
    def test_carries_prior_pass_without_replacing_an_override(self) -> None:
        ticket = Ticket.objects.create(issue_url="https://github.com/example/repo/issues/1")
        rubric = Rubric.objects.create(ticket=ticket)
        carried = RubricCriterion.objects.create(rubric=rubric, ordinal=0, text="old path stays valid")
        overridden = RubricCriterion.objects.create(rubric=rubric, ordinal=1, text="new path must be checked")
        prior = "a" * 40
        head = "b" * 40
        for criterion in (carried, overridden):
            criterion.record_grade(
                status="pass", grader_identity="cold-reviewer-one", reviewed_sha=prior, rationale="tests/old.py:1"
            )

        ReviewGrading(
            rubric,
            [{"ordinal": 1, "status": "fail", "rationale": "new evidence", "text_hash": overridden.text_hash}],
            frozenset({0, 1}),
            prior,
        ).apply(identity="cold-reviewer-two", head=head)

        grades = Ticket.objects.get(pk=ticket.pk).extra["rubric_grades_by_head"][head]
        assert grades[str(carried.pk)]["grader_identity"] == "cold-reviewer-one"
        assert grades[str(overridden.pk)]["status"] == "fail"
        assert grades[str(overridden.pk)]["grader_identity"] == "cold-reviewer-two"


class TestTheCoverageRefusalShowsTheAnswersTheRecorderAccepts(TestCase):
    scope = GradingScope(rubric_pk=3, ticket_pk=7, text_hashes={1: "abc"})

    def refusal(self, *, pre_open: bool) -> str:
        return rubric_coverage_error(self.scope, [], returned=None, pre_open=pre_open)

    def test_a_refusal_before_the_merge_request_opens_offers_deferred_beside_pass_and_fail(self) -> None:
        assert '"status": "pass"|"fail"|"deferred"' in self.refusal(pre_open=True)

    def test_a_refusal_for_an_opened_pull_request_offers_only_pass_and_fail(self) -> None:
        refusal = self.refusal(pre_open=False)

        assert '"status": "pass"|"fail"' in refusal
        assert "deferred" not in refusal
