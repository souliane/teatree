"""Recording a new plan makes the plan-sourced rubric rows the latest plan's criteria, not a pile of every plan's."""

import pytest
from django.test import TestCase

from teatree.core.models import PullRequest, Rubric, RubricCriterion, Session, Ticket
from teatree.core.models.plan_artifact import PlanArtifact
from teatree.core.models.rubric import RubricError
from teatree.core.models.rubric_phase_criteria import PHASE_CRITERIA
from teatree.core.models.rubric_replan import plan_row_key

_BASE = "a" * 40
_HEAD = "b" * 40
_CITATION = "unit: tests/teatree_core/models/test_rubric_replan.py"
_PASS = RubricCriterion.Status.PASS
_FAIL = RubricCriterion.Status.FAIL


def _adequacy(*criteria: str) -> dict:
    return {
        "design": {"content": "derive the plan rows"},
        "integration_seams": {"content": ["src/teatree/core/models/plan_artifact.py"]},
        "edge_cases": {"content": ["a re-plan"]},
        "test_strategy": {"content": "red-first through PlanArtifact.record"},
        "acceptance_criteria": {"content": list(criteria)},
    }


def _plan(ticket: Ticket, *criteria: str) -> PlanArtifact:
    return PlanArtifact.record(
        ticket=ticket, plan_text="plan", recorded_by="planner", base_sha=_BASE, adequacy=_adequacy(*criteria)
    )


def _ticket() -> Ticket:
    return Ticket.objects.create(overlay="acme", state=Ticket.State.WORK_STARTED)


def _rows(ticket: Ticket) -> list[RubricCriterion]:
    rubric = Rubric.objects.active_for_ticket(ticket)
    assert rubric is not None
    return list(rubric.criteria)


def _texts(ticket: Ticket) -> list[str]:
    return [row.text for row in _rows(ticket)]


def _row(ticket: Ticket, text: str) -> RubricCriterion:
    return next(row for row in _rows(ticket) if row.text == text)


def _grade(row: RubricCriterion, status: str) -> None:
    row.record_grade(status=status, grader_identity="cold-reviewer", reviewed_sha=_HEAD, rationale=_CITATION)


class TestEveryReplanLeavesTheLatestPlansRows(TestCase):
    def test_re_recording_the_same_criteria_leaves_one_row_each_with_identity_and_grade(self) -> None:
        ticket = _ticket()
        _plan(ticket, "A holds", "B holds")
        _grade(_row(ticket, "A holds"), "pass")
        before = [row.pk for row in _rows(ticket)]

        _plan(ticket, "A holds", "B holds")
        _plan(ticket, "A holds", "B holds")

        assert [row.pk for row in _rows(ticket)] == before
        kept = _row(ticket, "A holds")
        assert (kept.status, kept.grader_identity, kept.reviewed_sha) == (_PASS, "cold-reviewer", _HEAD)

    def test_a_changed_plan_drops_the_pending_rows_it_no_longer_states_and_adds_the_new_ones(self) -> None:
        ticket = _ticket()
        _plan(ticket, "A holds", "B holds", "C holds")

        _plan(ticket, "A holds", "D holds")
        _plan(ticket, "A holds", "E holds", "F holds")

        assert _texts(ticket) == ["A holds", "E holds", "F holds"]

    def test_a_graded_pass_row_the_plan_no_longer_states_is_dropped_and_ledgered(self) -> None:
        ticket = _ticket()
        _plan(ticket, "A holds", "B holds")
        _grade(_row(ticket, "B holds"), "pass")

        _plan(ticket, "A holds")

        assert _texts(ticket) == ["A holds"]
        dropped = (Ticket.objects.get(pk=ticket.pk).extra or {}).get("rubric_dropped") or []
        assert [(entry["text"], entry["status"]) for entry in dropped] == [("B holds", "pass")]

    def test_new_rows_take_fresh_ordinals_and_surviving_rows_keep_theirs(self) -> None:
        ticket = _ticket()
        _plan(ticket, "A holds", "B holds", "C holds")

        _plan(ticket, "C holds", "D holds")

        assert _row(ticket, "C holds").ordinal == 2
        assert _row(ticket, "D holds").ordinal == 3


class TestAFailingRowNeverVanishesWithAReplan(TestCase):
    def test_a_fail_row_the_new_plan_no_longer_states_stays_until_a_reviewer_regrades_it(self) -> None:
        ticket = _ticket()
        _plan(ticket, "A holds", "B holds")
        _grade(_row(ticket, "B holds"), "fail")

        _plan(ticket, "A holds")
        assert _texts(ticket) == ["A holds", "B holds"]
        assert _row(ticket, "B holds").status == _FAIL

        _grade(_row(ticket, "B holds"), "pass")
        _plan(ticket, "A holds")
        assert _texts(ticket) == ["A holds"]

    def test_a_fail_row_the_new_plan_states_again_keeps_its_grade(self) -> None:
        ticket = _ticket()
        _plan(ticket, "A holds", "B holds")
        _grade(_row(ticket, "B holds"), "fail")

        _plan(ticket, "B holds", "C holds")

        assert _texts(ticket) == ["B holds", "C holds"]
        assert _row(ticket, "B holds").status == _FAIL


class TestNormalisedTextIsTheIdentity(TestCase):
    def test_case_spacing_and_commit_hashes_do_not_make_a_new_row(self) -> None:
        ticket = _ticket()
        pinned = "The pipeline for 1a1a1a1a1a1a is green"
        _plan(ticket, pinned)
        graded = _row(ticket, pinned)
        _grade(graded, "pass")

        _plan(ticket, "the  PIPELINE for 2a2a2a2a2 is   green")

        assert _texts(ticket) == [pinned]
        assert (_row(ticket, pinned).pk, _row(ticket, pinned).status) == (graded.pk, _PASS)

    def test_rows_that_differ_only_in_a_commit_hash_and_a_merge_request_number_are_one_row(self) -> None:
        ticket = _ticket()
        _plan(ticket, "MR !97 head pipeline for 1a1a1a1a1a1a has status success")
        _plan(ticket, "MR !11 head pipeline for 2a2a2a2a2 has status success")
        _plan(ticket, "MR !63 head pipeline for 3a3a3a3a has status success")

        assert _texts(ticket) == ["MR !97 head pipeline for 1a1a1a1a1a1a has status success"]

    def test_numbered_steps_are_separate_rows(self) -> None:
        ticket = _ticket()

        _plan(ticket, "Step #1 passes", "Step #2 passes")
        _plan(ticket, "Step #1 passes", "Step #2 passes")

        assert _texts(ticket) == ["Step #1 passes", "Step #2 passes"]

    def test_words_and_numbers_that_only_look_like_hashes_stay_distinct(self) -> None:
        ticket = _ticket()

        _plan(
            ticket, "the page is defaced", "the page is effaced", "it returns 10000000 rows", "it returns 20000000 rows"
        )

        assert len(_texts(ticket)) == 4


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("Lint  passes", "lint passes"),
        ("head 1a1a1a1a1a1a is green", "head 2a2a2a2a2 is green"),
        ("at 1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a", "at abc1234"),
        ("MR !97 head 1a1a1a1a1a1a is green", "MR !11 head 2a2a2a2a2 is green"),
        ("issue #34 is closed", "Issue #35 is closed"),
        ("the head of MR 98 stays", "the head of MR 104 stays"),
        ("see MR !123 for the fix", "see MR !124 for the fix"),
        ("https://gitlab.com/g/p/-/merge_requests/12 is green", "https://gitlab.com/g/p/-/merge_requests/13 is green"),
        ("https://github.com/a/b/pull/9 is green", "https://github.com/a/b/pull/10 is green"),
        ("https://github.com/a/b/issues/34 is closed", "https://github.com/a/b/issues/35 is closed"),
    ],
)
def test_the_key_ignores_case_spacing_and_commit_hashes(left: str, right: str) -> None:
    assert plan_row_key(left) == plan_row_key(right)


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("a defaced page", "an effaced page"),
        ("returns 10000000", "returns 20000000"),
        ("head abc12", "head abc13"),
        ("Step #1 passes", "Step #2 passes"),
        ("criterion #3 holds", "criterion #4 holds"),
        ("row 7 holds", "row 8 holds"),
    ],
)
def test_the_key_keeps_what_is_not_a_commit_hash(left: str, right: str) -> None:
    assert plan_row_key(left) != plan_row_key(right)


class TestDuplicates(TestCase):
    def test_duplicates_inside_one_plan_collapse_to_one_row(self) -> None:
        ticket = _ticket()

        _plan(ticket, "A holds", "a  holds", "B at 1a1a1a1a1a1a", "B at 2a2a2a2a2")

        assert _texts(ticket) == ["A holds", "B at 1a1a1a1a1a1a"]

    def test_an_already_stacked_rubric_collapses_onto_the_failing_row(self) -> None:
        ticket = _ticket()
        _plan(ticket, "A holds at 1111aaa1", "Old holds")
        Rubric.add_criteria(ticket, ["A holds at 2222bbb2", "A holds at 3333ccc3", "A holds at 4444ddd4"])
        _grade(_row(ticket, "A holds at 3333ccc3"), "pass")
        _grade(_row(ticket, "A holds at 4444ddd4"), "fail")

        _plan(ticket, "A holds at 5555eee5")

        assert _texts(ticket) == ["A holds at 4444ddd4"]
        assert _row(ticket, "A holds at 4444ddd4").status == _FAIL

    def test_an_already_stacked_rubric_collapses_onto_the_graded_row_else_the_first(self) -> None:
        ticket = _ticket()
        _plan(ticket, "A holds at 1111aaa1", "B holds at 1111aaa1")
        Rubric.add_criteria(ticket, ["A holds at 2222bbb2", "B holds at 2222bbb2"])
        _grade(_row(ticket, "B holds at 2222bbb2"), "pass")

        _plan(ticket, "A holds at 3333ccc3", "B holds at 3333ccc3")

        assert _texts(ticket) == ["A holds at 1111aaa1", "B holds at 2222bbb2"]


class TestRowsThatAreNotThePlans(TestCase):
    def test_a_row_no_plan_ever_stated_is_left_alone(self) -> None:
        ticket = _ticket()
        Rubric.add_criteria(ticket, ["the issue's acceptance bullet holds"])
        _plan(ticket, "A holds")

        _plan(ticket, "B holds")

        assert _texts(ticket) == ["the issue's acceptance bullet holds", "B holds"]

    def test_the_phase_row_stays_exactly_once_whatever_the_plans_state(self) -> None:
        ticket = _ticket()
        Session.objects.create(ticket=ticket).visit_phase("planning")
        template = PHASE_CRITERIA["planning"]
        _plan(ticket, template, "A holds")
        assert _texts(ticket).count(template) == 1

        _plan(ticket, "B holds")
        _plan(ticket, template.upper(), "B holds")
        Session.objects.create(ticket=ticket).visit_phase("planning")

        assert sorted(_texts(ticket)) == sorted([template, "B holds"])

    def test_a_plan_declaring_no_criteria_changes_nothing(self) -> None:
        ticket = _ticket()
        _plan(ticket, "A holds")
        manifest = _adequacy()
        manifest["acceptance_criteria"] = {"none_reason": "docs only"}

        PlanArtifact.record(ticket=ticket, plan_text="docs", recorded_by="planner", base_sha=_BASE, adequacy=manifest)
        PlanArtifact.record_bypass(ticket=ticket, plan_text="[audited bypass by alice] hotfix", recorded_by="alice")

        assert _texts(ticket) == ["A holds"]

    def test_a_refused_replan_leaves_every_row_in_place(self) -> None:
        ticket = _ticket()
        _plan(ticket, "A holds", "B holds")

        with pytest.raises(RubricError, match="INACTION"):
            _plan(ticket, "the existing suite passes UNMODIFIED")

        assert _texts(ticket) == ["A holds", "B holds"]
        assert PlanArtifact.objects.filter(ticket=ticket).count() == 1


class TestAReviewerPlanFeedsTheOwnersRubric(TestCase):
    def setUp(self) -> None:
        self.owner = Ticket.objects.create(
            overlay="acme", issue_url="https://github.com/acme/repo/issues/1", state=Ticket.State.PR_OPENED
        )
        url = "https://github.com/acme/repo/pull/9"
        PullRequest.objects.create(ticket=self.owner, overlay="acme", repo="acme/repo", iid="9", url=url)
        self.reviewer = Ticket.objects.create(overlay="acme", role=Ticket.Role.REVIEWER, issue_url=url)

    def test_a_reviewer_replan_drops_only_its_own_earlier_rows_and_keeps_the_owners(self) -> None:
        _plan(self.owner, "Owner row holds", "Shared row holds")
        _plan(self.reviewer, "Review row holds", "Shared row holds")

        _plan(self.reviewer, "Other review row holds")

        assert _texts(self.owner) == ["Owner row holds", "Shared row holds", "Other review row holds"]

    def test_an_owner_replan_leaves_the_reviewers_rows(self) -> None:
        _plan(self.owner, "Owner row holds")
        _plan(self.reviewer, "Review row holds")

        _plan(self.owner, "New owner row holds")

        assert _texts(self.owner) == ["Review row holds", "New owner row holds"]
