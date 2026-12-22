"""A merge_safe verdict that grades a non-plan criterion FAIL is recorded as a HOLD on the first answer."""

from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.agents.attempt_recorder import record_result_envelope
from teatree.agents.envelope_refusal import MALFORMED_RUBRIC_GRADES_PREFIX
from teatree.core.models import DeferredQuestion, ReviewVerdict, RubricCriterion, Task, Ticket
from teatree.core.models.finding_standard import RUBRIC_ROW_BASIS, FindingKind
from teatree.core.models.rubric import criterion_text_hash
from teatree.core.models.self_review import SelfReview
from teatree.core.review.verdict_findings import postable_rows
from teatree.loop.transient_requeue import requeue_transient_failed
from tests.teatree_agents.test_review_envelope_recorder import (
    _AC,
    _BLOCKING_CODE_FINDING,
    _HEAD,
    _PR_ID,
    _SLUG,
    _author_ticket,
    _criteria,
    _envelope,
    _full_pass,
    _hold_envelope,
    _reviewing_task_via_dispatch,
)

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db

UNMET = "the second criterion is not met: nothing stamps it"
DESCRIPTION_ROW = "the MR description names every persisted-product change"
MACHINERY_ROW = "the summary page shows the AI disclosure banner to every customer"


def _grades(*failed: int, rows: tuple[str, ...] = ()) -> list[dict[str, object]]:
    grades = [
        {**grade, "status": "fail", "rationale": UNMET} if ordinal in failed else grade
        for ordinal, grade in enumerate(_full_pass())
    ]
    if not rows:
        return grades
    return [{**grade, "text_hash": criterion_text_hash(text)} for grade, text in zip(grades, rows, strict=True)]


def _contradiction(*failed: int, rows: tuple[str, ...] = ()) -> dict[str, object]:
    return _envelope(grades=_grades(*(failed or (1,)), rows=rows), verdict="merge_safe")


def _recorded() -> ReviewVerdict:
    return ReviewVerdict.objects.get(slug=_SLUG, pr_id=_PR_ID, reviewed_sha=_HEAD)


class TestTheFirstContradictionIsRecordedAsAHold(TestCase):
    def test_it_is_recorded_with_no_error_and_leaves_nothing_to_retry(self) -> None:
        ticket = _author_ticket()
        task = _reviewing_task_via_dispatch()

        attempt = record_result_envelope(task, _contradiction(), phase="reviewing")

        assert attempt.error == ""
        assert _recorded().verdict == ReviewVerdict.Verdict.HOLD
        assert not ReviewVerdict.objects.filter(slug=_SLUG, pr_id=_PR_ID, verdict=ReviewVerdict.Verdict.MERGE_SAFE)
        assert [c.status for c in _criteria(ticket)] == [RubricCriterion.Status.PASS, RubricCriterion.Status.FAIL]
        assert Task.objects.get(pk=task.pk).status != Task.Status.FAILED
        with patch("teatree.backends.loader.pr_is_merged_or_closed", return_value=False):
            assert requeue_transient_failed() == 0

    def test_its_blocking_finding_carries_the_failed_criterion_its_text_and_the_merge_safe_answer(self) -> None:
        _author_ticket()

        record_result_envelope(_reviewing_task_via_dispatch(), _contradiction(), phase="reviewing")

        [finding] = _recorded().structured_findings
        assert finding.kind == "blocking"
        assert "#1" in finding.summary
        assert "merge_safe" in finding.summary
        assert _AC[1] in finding.summary
        assert UNMET in finding.summary
        assert "pr-description" not in finding.summary
        assert not DeferredQuestion.objects.exists()

    def test_every_failed_criterion_gets_its_own_blocking_finding(self) -> None:
        _author_ticket()

        attempt = record_result_envelope(_reviewing_task_via_dispatch(), _contradiction(0, 1), phase="reviewing")

        assert attempt.error == ""
        findings = _recorded().structured_findings
        assert [finding.kind for finding in findings] == ["blocking", "blocking"]
        assert [_AC[0] in findings[0].summary, _AC[1] in findings[1].summary] == [True, True]

    def test_a_failed_row_about_the_description_names_the_edit_that_fixes_it(self) -> None:
        ticket = _author_ticket(criteria=[_AC[0], DESCRIPTION_ROW])

        record_result_envelope(
            _reviewing_task_via_dispatch(),
            _envelope(grades=_grades(1, rows=(_AC[0], DESCRIPTION_ROW))),
            phase="reviewing",
        )

        [finding] = _recorded().structured_findings
        assert DESCRIPTION_ROW in finding.summary
        assert f"ticket pr-description {ticket.pk}" in finding.summary
        assert (finding.kind, finding.subject, finding.basis) == (FindingKind.BLOCKING, "", "description_row")
        assert _recorded().verdict == ReviewVerdict.Verdict.HOLD

    def test_every_row_finding_is_marked_as_the_factorys_own_and_never_becomes_a_row_a_colleague_reads(self) -> None:
        _author_ticket()

        record_result_envelope(_reviewing_task_via_dispatch(), _contradiction(0, 1), phase="reviewing")

        assert [finding.basis for finding in _recorded().structured_findings] == [RUBRIC_ROW_BASIS] * 2
        assert postable_rows(_recorded()) == []

    def test_a_failed_row_about_the_description_never_becomes_a_row_a_colleague_reads(self) -> None:
        _author_ticket(criteria=[_AC[0], DESCRIPTION_ROW])

        record_result_envelope(
            _reviewing_task_via_dispatch(), _contradiction(rows=(_AC[0], DESCRIPTION_ROW)), phase="reviewing"
        )

        assert [finding.basis for finding in _recorded().structured_findings] == ["description_row"]
        assert postable_rows(_recorded()) == []

    def test_a_failed_row_whose_criterion_names_a_word_the_wording_screen_refuses_is_still_recorded(self) -> None:
        _author_ticket(criteria=[_AC[0], MACHINERY_ROW])

        attempt = record_result_envelope(
            _reviewing_task_via_dispatch(), _contradiction(rows=(_AC[0], MACHINERY_ROW)), phase="reviewing"
        )

        assert attempt.error == ""
        [finding] = _recorded().structured_findings
        assert MACHINERY_ROW in finding.summary
        assert _recorded().verdict == ReviewVerdict.Verdict.HOLD

    def test_a_finding_the_reviewer_wrote_with_such_a_word_is_still_returned_for_rewording(self) -> None:
        _author_ticket()
        worded = {**_BLOCKING_CODE_FINDING, "summary": "the AI summary helper retries forever"}

        attempt = record_result_envelope(_reviewing_task_via_dispatch(), _hold_envelope(worded), phase="reviewing")

        assert "plain review language" in attempt.error
        assert not ReviewVerdict.objects.filter(slug=_SLUG, pr_id=_PR_ID).exists()

    def test_the_self_review_reads_back_as_a_hold_that_routes_to_coding_and_not_to_planning(self) -> None:
        _author_ticket()
        task = _reviewing_task_via_dispatch()
        record_result_envelope(task, _contradiction(), phase="reviewing")

        review = SelfReview.of_task(task)

        assert review is not None
        assert review.is_hold
        assert not review.is_planning_hold
        assert _AC[1] in review.rework_reason()

    def test_a_ticket_in_two_repos_owes_no_integration_review_for_the_hold_it_is_recorded_as(self) -> None:
        ticket = _author_ticket()
        Ticket.objects.filter(pk=ticket.pk).update(repos=["example-factory", "billingapi"])

        attempt = record_result_envelope(_reviewing_task_via_dispatch(), _contradiction(), phase="reviewing")

        assert attempt.error == ""
        assert _recorded().verdict == ReviewVerdict.Verdict.HOLD


class TestConsistentAnswersAreRecordedAsReturned(TestCase):
    def test_a_passing_merge_safe_is_recorded_untouched(self) -> None:
        ticket = _author_ticket()

        attempt = record_result_envelope(
            _reviewing_task_via_dispatch(), _envelope(grades=_grades(), verdict="merge_safe"), phase="reviewing"
        )

        assert attempt.error == ""
        assert _recorded().is_merge_safe()
        assert [c.status for c in _criteria(ticket)] == [RubricCriterion.Status.PASS] * 2

    def test_a_hold_over_a_failed_row_keeps_its_own_findings(self) -> None:
        ticket = _author_ticket()
        answer = _hold_envelope(_BLOCKING_CODE_FINDING)
        answer["review_verdict"]["rubric_grades"] = _grades(1)  # ty: ignore[invalid-assignment, not-subscriptable]

        attempt = record_result_envelope(_reviewing_task_via_dispatch(), answer, phase="reviewing")

        assert attempt.error == ""
        recorded = _recorded()
        assert recorded.verdict == ReviewVerdict.Verdict.HOLD
        assert [finding.summary for finding in recorded.structured_findings] == ["retry loops"]
        assert [c.status for c in _criteria(ticket)] == [RubricCriterion.Status.PASS, RubricCriterion.Status.FAIL]


class TestAnUngradedRowStaysRefused(TestCase):
    def test_a_merge_safe_leaving_a_row_ungraded_records_nothing(self) -> None:
        _author_ticket()
        ungraded = _envelope(grades=_grades()[:1], verdict="merge_safe")

        attempt = record_result_envelope(_reviewing_task_via_dispatch(), ungraded, phase="reviewing")

        assert attempt.error.startswith(MALFORMED_RUBRIC_GRADES_PREFIX)
        assert "ungraded" in attempt.error
        assert not ReviewVerdict.objects.filter(slug=_SLUG, pr_id=_PR_ID).exists()
