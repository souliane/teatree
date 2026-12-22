"""The grade shape a reviewer is shown offers the answers the recorder accepts, and no other."""

import pytest

from teatree.core.models.rubric_grading_rules import (
    GRADE_ANSWERS,
    GRADE_DEFERRED,
    GRADED_STATUSES,
    grade_rule_lines,
    grade_shape,
)


@pytest.mark.parametrize("answer", GRADE_ANSWERS)
def test_every_answer_a_pre_open_verdict_may_return_appears_in_the_shape(answer: str) -> None:
    assert f'"{answer}"' in grade_shape(pre_open=True)


@pytest.mark.parametrize("answer", GRADED_STATUSES)
def test_every_status_an_opened_pull_request_accepts_appears_in_the_shape(answer: str) -> None:
    assert f'"{answer}"' in grade_shape()


def test_the_shape_of_an_opened_pull_request_never_offers_the_deferred_answer() -> None:
    assert GRADE_DEFERRED not in grade_shape()


def test_the_refusal_of_any_other_status_is_scoped_to_an_open_merge_request() -> None:
    rules = " ".join(line.strip() for line in grade_rule_lines())

    assert "once the merge request is open, a status other than pass or fail is refused too" in rules
