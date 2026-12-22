"""A finding a reviewer called blocking is fixed or answered: it never turns a hold into a pass and never vanishes."""

from pathlib import Path
from unittest.mock import patch

import pytest
import yaml
from django.test import TestCase, override_settings
from django.utils import timezone

from teatree.agents.phase_blocks import phase_specific_lines
from teatree.agents.review_envelope_recorder import record_returned_review_envelope
from teatree.agents.review_nit_policy import normalize_review_envelope
from teatree.core.models import DeferredQuestion, Task, TaskAttempt, Ticket
from teatree.core.models.check_first import CHECK_FIRST_HEADING, CheckOutcome, asked_checks, unanswered_checks_error
from teatree.core.models.finding_standard import Finding
from teatree.core.models.repeated_hold import queue_rework
from teatree.core.models.self_review import SelfReview
from tests.teatree_core._self_review_helpers import author_ticket, completed_self_review, head, self_review_result
from tests.teatree_core._unproved_blocker_cases import (
    A_VENUE_NOTE,
    HOLD_ON_A_PROSE_CHANGE,
    HOLD_WITH_ONE_SHOWN_AND_FOUR_READ,
    OPTIONAL_WORDING,
    READ_ONLY_BLOCKERS,
    SHOWN_IN_CODE,
    SHOWN_IN_PROSE,
)

LEFT_OUT = "change no code for them"


def _answers(ids: list[str], outcome: str = CheckOutcome.NOT_TRUE) -> list[dict[str, str]]:
    return [{"id": id_, "outcome": outcome, "evidence": f"tests/test_{id_}.py passes unchanged"} for id_ in ids]


def _recorded(ticket: Ticket, findings: list[dict[str, object]], *, sha: str) -> SelfReview:
    """The review as the recorder keeps it, on a completed reviewing task."""
    task = completed_self_review(ticket, "hold", findings=findings, reviewed_sha=sha)
    result = self_review_result("hold", findings=findings, reviewed_sha=sha)
    assert record_returned_review_envelope(task, result, phase="reviewing") == ""
    task.attempts.update(result=result)
    review = SelfReview.of_task(task)
    assert review is not None
    return review


class TestAReviewOfAProseChange(TestCase):
    def test_a_reproduced_blocker_on_a_markdown_file_holds_and_goes_to_the_coder_as_a_fix(self) -> None:
        review = _recorded(author_ticket(), HOLD_ON_A_PROSE_CHANGE, sha=head(1))

        assert (review.verdict, review.holds_on_a_blocker) == ("hold", True)
        reason = review.rework_reason()
        assert f"- [high] docs/smoke/SMOKE_RUBRIC.md:27 — {SHOWN_IN_PROSE['summary']}" in reason
        assert asked_checks(reason) == {}
        assert f"- 1 other finding(s) are left out of this fix: {LEFT_OUT}" in reason

    def test_what_the_reviewer_calls_optional_or_low_on_a_markdown_file_still_holds_nothing(self) -> None:
        optional = {**SHOWN_IN_PROSE, "necessity": "optional"}
        low = {**SHOWN_IN_PROSE, "severity": "low"}

        for finding in (optional, low, OPTIONAL_WORDING):
            envelope = normalize_review_envelope({"verdict": "hold", "findings": [finding]})
            assert envelope["verdict"] == "merge_safe", finding


class TestAReviewThatReadMoreThanItRan(TestCase):
    def test_the_blocker_that_was_run_is_a_fix_and_each_one_that_was_read_is_checked_first(self) -> None:
        reason = _recorded(author_ticket(), HOLD_WITH_ONE_SHOWN_AND_FOUR_READ, sha=head(1)).rework_reason()

        fixes, checks = reason.split("\nCheck first", 1)
        assert str(SHOWN_IN_CODE["summary"]) in fixes
        assert list(asked_checks(reason)) == ["C1", "C2", "C3", "C4"]
        for finding in READ_ONLY_BLOCKERS:
            assert str(finding["summary"]) not in fixes
            assert str(finding["summary"]) in checks
        assert f"- 1 other finding(s) are left out of this fix: {LEFT_OUT}" in reason

    def test_a_hold_resting_only_on_what_was_read_stays_a_hold_and_its_record_says_why(self) -> None:
        review = _recorded(author_ticket(), READ_ONLY_BLOCKERS, sha=head(1))

        assert (review.verdict, review.holds_on_a_blocker, review.passed) == ("hold", True, False)
        assert [(held.finding.kind, held.finding.unproved_blocker) for held in review.findings] == [("note", True)] * 4
        assert LEFT_OUT not in review.rework_reason()

    def test_the_mark_survives_being_stored_and_read_again(self) -> None:
        for raw in READ_ONLY_BLOCKERS:
            stored = Finding.from_dict(raw).as_dict()
            assert stored["unproved_blocker"] is True
            assert Finding.from_dict(stored).as_dict() == stored

    def test_a_note_or_a_finding_outside_the_change_is_not_marked(self) -> None:
        outside = {**READ_ONLY_BLOCKERS[0], "scope": "outside_change"}
        optional = {**READ_ONLY_BLOCKERS[0], "necessity": "optional"}
        about_the_description = {**READ_ONLY_BLOCKERS[0], "subject": "mr_description"}

        for finding in (A_VENUE_NOTE, outside, optional, about_the_description, SHOWN_IN_CODE):
            assert "unproved_blocker" not in Finding.from_dict(finding).as_dict(), finding

    def test_a_finding_that_was_only_read_and_is_then_shown_is_not_settled_by_the_earlier_review(self) -> None:
        ticket = author_ticket()
        read = READ_ONLY_BLOCKERS[0]
        _recorded(ticket, [read], sha=head(1))

        with patch("teatree.core.models.self_review.get_resolver", return_value=lambda *_args: True):
            shown = _recorded(
                ticket, [{**read, "basis": "executed", "reproduction": "pytest -> 1 failed"}], sha=head(1)
            )
            assert (shown.verdict, shown.holds_on_a_blocker) == ("hold", True)


class TestTheCoderAnswersWhatHeWasAskedToCheck(TestCase):
    def setUp(self) -> None:
        self.reason = _recorded(author_ticket(), HOLD_WITH_ONE_SHOWN_AND_FOUR_READ, sha=head(1)).rework_reason()

    def test_a_result_that_leaves_a_point_open_is_sent_back_naming_it(self) -> None:
        error = unanswered_checks_error(self.reason, {"checked_findings": _answers(["C1", "C3"])})

        assert error.startswith("missing required evidence")
        assert "C2, C4" in error

    def test_an_answer_without_evidence_or_with_another_outcome_is_no_answer(self) -> None:
        blank = {"id": "C1", "outcome": "fixed", "evidence": " "}
        other = {"id": "C2", "outcome": "later", "evidence": "x"}

        error = unanswered_checks_error(self.reason, {"checked_findings": [blank, other, *_answers(["C3", "C4"])]})

        assert "C1, C2" in error

    def test_every_point_answered_is_accepted(self) -> None:
        answers = [*_answers(["C1", "C2"], CheckOutcome.FIXED), *_answers(["C3", "C4"])]

        assert unanswered_checks_error(self.reason, {"checked_findings": answers}) == ""

    def test_a_round_that_was_asked_nothing_or_that_stops_for_an_admin_owes_no_answer(self) -> None:
        assert unanswered_checks_error("Auto-scheduled coding", {}) == ""
        assert unanswered_checks_error(self.reason, {"needs_user_input": True}) == ""


def _finish_round(ticket: Ticket, *, answer: bool = True) -> Task:
    """The newest queued coding round, completed with an answer to each point it was asked to check."""
    rework = Task.objects.filter(ticket=ticket, phase="coding").latest("pk")
    answers = _answers(list(asked_checks(rework.execution_reason))) if answer else []
    TaskAttempt.objects.create(
        task=rework, ended_at=timezone.now(), exit_code=0, result={"summary": "checked", "checked_findings": answers}
    )
    Task.objects.filter(pk=rework.pk).update(status=Task.Status.COMPLETED)
    return rework


class TestTheNextReviewReadsWhatCameOut(TestCase):
    def setUp(self) -> None:
        self.ticket = author_ticket()
        queue_rework(self.ticket, _recorded(self.ticket, READ_ONLY_BLOCKERS[:2], sha=head(1)))

    def _brief(self) -> str:
        review = completed_self_review(self.ticket, "merge_safe", reviewed_sha=head(2))
        return "\n".join(phase_specific_lines(review, "reviewing"))

    def test_the_brief_carries_each_point_with_its_outcome_and_evidence(self) -> None:
        _finish_round(self.ticket)

        brief = self._brief()

        assert f"{READ_ONLY_BLOCKERS[0]['summary']}: not_true (tests/test_C1.py passes unchanged)" in brief
        assert f"{READ_ONLY_BLOCKERS[1]['summary']}: not_true (tests/test_C2.py passes unchanged)" in brief

    def test_a_round_whose_answers_were_not_kept_is_named_as_such(self) -> None:
        _finish_round(self.ticket, answer=False)

        assert f"{READ_ONLY_BLOCKERS[0]['summary']}: no answer was recorded" in self._brief()


class TestItEnds(TestCase):
    @override_settings(MAX_PHASE_ITERATIONS=2)
    def test_a_reviewer_who_never_shows_his_point_reaches_the_limit_on_rounds_and_then_a_person(self) -> None:
        ticket = author_ticket()
        laps = 0
        while not DeferredQuestion.objects.exists():
            laps += 1
            assert laps <= 4, "the rounds never end"
            queue_rework(ticket, _recorded(ticket, READ_ONLY_BLOCKERS[:1], sha=head(laps)))
            if not DeferredQuestion.objects.exists():
                _finish_round(ticket)

        assert laps == 4
        assert Task.objects.filter(ticket=ticket, phase="coding").count() == 3


@pytest.mark.parametrize("path", ["skills/review/SKILL.md", "docs/blueprint/self-review-hold.md"])
def test_the_texts_name_the_answer_the_result_carries(path: str) -> None:
    assert "checked_findings" in (Path(__file__).parents[2] / path).read_text(encoding="utf-8")


def test_the_eval_hands_the_coder_the_words_the_brief_uses() -> None:
    rows = yaml.safe_load((Path(__file__).parents[2] / "evals/scenarios/code.yaml").read_text(encoding="utf-8"))
    prompts = {row["name"]: " ".join(row["prompt"].split()) for row in rows}

    assert CHECK_FIRST_HEADING in prompts["coding_checks_an_unproved_blocker_before_fixing_it"]
