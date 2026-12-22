from typing import TYPE_CHECKING

from teatree.agents.envelope_contract import anti_vacuity_instruction, refused_envelope_instruction
from teatree.agents.harness_dispatch import DispatchHarness, _skill_route_selection, resolve_dispatch_harness
from teatree.agents.result_envelope_shape import validate_result_keys
from teatree.agents.review_context_recorder import anti_vacuity_gap
from teatree.config.agent_spawn import AgentRouteCandidate
from teatree.core.factory.halted_retries import halted_retry_signals
from teatree.core.modelkit.task_failure_taxonomy import (
    COMMENT_CHECK_PREFIX,
    HALT_STAMP,
    MALFORMED_RUBRIC_GRADES_PREFIX,
    VENUE_LIMIT_PREFIX,
    WRONG_HEAD_RETRY_PREFIX,
)
from teatree.core.models import DeferredQuestion, Rubric, Task, TaskAttempt
from teatree.incidents.route_fallback import RouteSweep, failed_route_candidates, route_sweep
from teatree.loop.transient_requeue import requeue_transient_failed
from tests._control_store import ControlStore
from tests._routed_dispatch_kit import route_entries, use_config_db
from tests.teatree_incidents.test_route_fallback import CLAUDE, SECOND, WORK_REFUSED, _RouteFallbackCase

if TYPE_CHECKING:
    from teatree.core.models.types import RubricGrade

CORRECTIVE_MARKER = "[auto-corrective-retry]"
REVIEW_SKILL = "review"
REVIEW_ROUTE = (AgentRouteCandidate(CLAUDE, "claude-opus-5-5"), AgentRouteCandidate(SECOND, "gpt-6.1-sol"))
CLAUDE_FIRST, OTHER_SECOND = 0, 1
CONTEXT_EXHAUSTED = "result_error: compaction_blocked: the transcript has no room left"
VENUE_LIMIT = f"{VENUE_LIMIT_PREFIX}Tests cannot run here; the review guidance and the plan are unavailable"
UNBACKED_CLAIM = (
    f"review verdict recording refused: {COMMENT_CHECK_PREFIX}finding 2 states a claim that nothing in the diff backs"
)
UNGRADED_RUBRIC = f"{MALFORMED_RUBRIC_GRADES_PREFIX}criteria #8, #9 of ticket 710 are ungraded (returned no grades)"
HEAD = "a" * 40
WRONG_HEAD = f"{WRONG_HEAD_RETRY_PREFIX}{HEAD}; checkout resolved to {'b' * 40}: HEAD differs"


def _a_grade_of_a_row_the_rubric_lacks(ticket_rubric: Rubric) -> str:
    grade: RubricGrade = {"ordinal": 8, "text_hash": "h", "status": "fail", "rationale": "the measurement is missing"}
    return f"{MALFORMED_RUBRIC_GRADES_PREFIX}{ticket_rubric.grading_scope().grade_refusal(grade)}"


def _the_note_for_an_envelope(refusal: str) -> str:
    return refused_envelope_instruction(refusal)


def _the_note_for_the_anti_vacuity_block(refusal: str) -> str:
    return anti_vacuity_instruction(refusal)


def _the_note_for_a_comment(refusal: str) -> str:
    return f"Revise the refused review comment, validate it against the current diff, and retry: {refusal}"


def _the_note_for_rubric_grades(refusal: str) -> str:
    return (
        f"Your rubric grades were refused ({refusal}). Grade every criterion listed under TICKET RUBRIC "
        "as it reads now, then return the whole rubric_grades array and complete result envelope."
    )


def _unpin_the_reviewing_phase(store: ControlStore) -> None:
    """The fake lanes carry no real harness name, so the reviewing phase must not pin its harness."""
    store.set_setting("agent_stage_models", {"reviewing": {"harness": ""}})


class _AReviewOnAFallbackRoute(_RouteFallbackCase):
    """Candidate 0 is the Claude lane, candidate 1 the second lane, as the review route is configured."""

    def setUp(self) -> None:
        super().setUp()
        _unpin_the_reviewing_phase(use_config_db(self, {REVIEW_SKILL: route_entries(REVIEW_ROUTE)}))
        Task.objects.filter(pk=self.task.pk).update(phase="reviewing")
        self.task.refresh_from_db()

    def lap(self, error: str, *, candidate: int) -> TaskAttempt:
        route = REVIEW_ROUTE[candidate]
        self.task.refresh_from_db()
        if self.task.status != Task.Status.CLAIMED:
            self.task.claim(claimed_by="loop-slot")
        attempt = TaskAttempt.objects.create(
            task=self.task,
            exit_code=1,
            error=error,
            selected_harness=route.harness,
            selected_model=route.model,
            route_candidate_index=candidate,
            route_source_skill=REVIEW_SKILL,
        )
        self.task.fail(reason=error, by_holder=True)
        self.task.refresh_from_db()
        return attempt

    def _dispatch(self, task: Task | None = None, *, skill: str = REVIEW_SKILL) -> DispatchHarness:
        return resolve_dispatch_harness(task or self.task, phase="reviewing", skills=[skill])

    def next_candidate(self) -> int | None:
        return self._dispatch().route_candidate_index

    def reopened_note(self) -> str:
        self.task.refresh_from_db()
        assert self.task.status == Task.Status.PENDING
        return self.task.execution_reason


class TestARefusedReviewIsCorrectedOnItsOwnCandidate(_AReviewOnAFallbackRoute):
    def _assert_corrected_in_place(self, refusal: str, expected_note: str) -> None:
        attempt = self.lap(refusal, candidate=CLAUDE_FIRST)

        assert route_sweep(self.task, attempt, _skill_route_selection) is None
        assert failed_route_candidates(self.task, REVIEW_ROUTE) == {}
        assert requeue_transient_failed() == 1

        assert self.reopened_note().endswith(f"{CORRECTIVE_MARKER} {expected_note}")
        assert self.next_candidate() == CLAUDE_FIRST

    def test_a_grade_of_a_row_the_rubric_lacks_gets_the_rubric_note_on_the_claude_lane(self) -> None:
        refusal = _a_grade_of_a_row_the_rubric_lacks(Rubric.objects.create(ticket=self.task.ticket))
        assert "no criterion with ordinal 8" in refusal

        self._assert_corrected_in_place(refusal, _the_note_for_rubric_grades(refusal))

    def test_a_missing_anti_vacuity_block_gets_the_block_note_on_the_claude_lane(self) -> None:
        refusal = anti_vacuity_gap(None)

        self._assert_corrected_in_place(refusal, _the_note_for_the_anti_vacuity_block(refusal))

    def test_a_malformed_anti_vacuity_block_gets_the_block_note_on_the_claude_lane(self) -> None:
        refusal = anti_vacuity_gap({"ac_coverage": "mapped", "revert_fix_red": "ran the revert"})

        self._assert_corrected_in_place(refusal, _the_note_for_the_anti_vacuity_block(refusal))

    def test_an_unknown_top_level_key_gets_the_envelope_note_on_the_claude_lane(self) -> None:
        refusal = validate_result_keys({"summary": "reviewed", "bogus": "x"})
        assert "unexpected keys: bogus" in refusal

        self._assert_corrected_in_place(refusal, _the_note_for_an_envelope(refusal))

    def test_a_comment_that_failed_the_check_gets_the_comment_note_on_the_claude_lane(self) -> None:
        self._assert_corrected_in_place(UNBACKED_CLAIM, _the_note_for_a_comment(UNBACKED_CLAIM))

    def test_ungraded_rubric_criteria_get_the_rubric_note_on_the_claude_lane(self) -> None:
        self._assert_corrected_in_place(UNGRADED_RUBRIC, _the_note_for_rubric_grades(UNGRADED_RUBRIC))

    def test_a_repeated_refusal_is_held_visibly_and_never_moves_to_the_second_lane(self) -> None:
        refusal = validate_result_keys({"summary": "reviewed", "bogus": "x"})
        self._assert_corrected_in_place(refusal, _the_note_for_an_envelope(refusal))

        second = self.lap(refusal, candidate=CLAUDE_FIRST)

        assert route_sweep(self.task, second, _skill_route_selection) is None
        assert requeue_transient_failed() == 0
        self.task.refresh_from_db()
        assert self.task.status == Task.Status.FAILED
        assert HALT_STAMP in self.task.execution_reason
        assert self.task.execution_reason.count(CORRECTIVE_MARKER) == 1
        assert self.next_candidate() == CLAUDE_FIRST
        assert not DeferredQuestion.objects.exists()


class TestAGenuineRouteFailureStillMovesToTheNextCandidate(_AReviewOnAFallbackRoute):
    def _assert_rotates(self, error: str) -> None:
        attempt = self.lap(error, candidate=CLAUDE_FIRST)

        assert route_sweep(self.task, attempt, _skill_route_selection) == RouteSweep(reopen=True)
        assert requeue_transient_failed() == 1
        assert self.next_candidate() == OTHER_SECOND

    def test_work_that_never_landed_moves_to_the_second_lane(self) -> None:
        self._assert_rotates(WORK_REFUSED)

    def test_an_exhausted_context_moves_to_the_second_lane(self) -> None:
        self._assert_rotates(CONTEXT_EXHAUSTED)

    def test_a_dispatch_the_lane_refused_before_it_opened_moves_to_the_second_lane(self) -> None:
        self._assert_rotates("harness_refused: no executable for this harness")

    def test_a_refused_envelope_of_a_task_that_is_not_a_review_still_moves_to_the_next_candidate(self) -> None:
        Task.objects.filter(pk=self.task.pk).update(phase="coding")
        for refusal in (
            validate_result_keys({"summary": "done", "bogus": "x"}),
            UNGRADED_RUBRIC,
            UNBACKED_CLAIM,
        ):
            Task.objects.filter(pk=self.task.pk).update(status=Task.Status.PENDING, failure_reason="")
            attempt = self.lap(refusal, candidate=CLAUDE_FIRST)

            assert route_sweep(self.task, attempt, _skill_route_selection) == RouteSweep(reopen=True)
            TaskAttempt.objects.filter(task=self.task).delete()


class TestAHeadRefusalIsCorrectedOnItsOwnCandidate(_AReviewOnAFallbackRoute):
    def test_a_wrong_head_checkout_gets_its_note_on_the_claude_lane(self) -> None:
        attempt = self.lap(WRONG_HEAD, candidate=CLAUDE_FIRST)

        assert route_sweep(self.task, attempt, _skill_route_selection) is None
        assert requeue_transient_failed() == 1
        assert f"live pull request head {HEAD}" in self.reopened_note()
        assert self.next_candidate() == CLAUDE_FIRST


class TestAVenueLimitRetiresItsCandidateForTheTask(_AReviewOnAFallbackRoute):
    def _the_claude_lane_fails_then_the_second_lane_cannot_review(self) -> None:
        self.lap(WORK_REFUSED, candidate=CLAUDE_FIRST)
        assert requeue_transient_failed() == 1
        assert self.next_candidate() == OTHER_SECOND
        self.lap(VENUE_LIMIT, candidate=OTHER_SECOND)

    def test_the_next_review_attempt_runs_on_the_claude_lane(self) -> None:
        self._the_claude_lane_fails_then_the_second_lane_cannot_review()

        assert requeue_transient_failed() == 1

        self.task.refresh_from_db()
        assert self.task.status == Task.Status.PENDING
        assert self.next_candidate() == CLAUDE_FIRST

    def test_the_second_lane_is_never_dispatched_again_for_that_task(self) -> None:
        self._the_claude_lane_fails_then_the_second_lane_cannot_review()
        assert requeue_transient_failed() == 1
        assert self.next_candidate() == CLAUDE_FIRST

        self.lap(WORK_REFUSED, candidate=CLAUDE_FIRST)

        assert requeue_transient_failed() == 0
        self.task.refresh_from_db()
        assert self.task.status == Task.Status.FAILED
        assert HALT_STAMP in self.task.execution_reason
        assert self.next_candidate() == CLAUDE_FIRST

    def test_a_venue_limit_is_not_counted_as_a_failure_of_the_candidate_that_answered_it(self) -> None:
        self._the_claude_lane_fails_then_the_second_lane_cannot_review()

        assert set(failed_route_candidates(self.task, REVIEW_ROUTE)) == {CLAUDE_FIRST}

    def test_the_venue_limit_keeps_the_claude_lane_available_when_the_claude_lane_has_not_failed(self) -> None:
        self.refusals[CLAUDE] = "claude window is active"
        self.lap(VENUE_LIMIT, candidate=OTHER_SECOND)
        self.refusals.pop(CLAUDE)

        assert requeue_transient_failed() == 1
        assert self.next_candidate() == CLAUDE_FIRST

    def test_a_task_with_no_review_capable_candidate_left_is_held_visibly_and_asks_nobody(self) -> None:
        self.lap(VENUE_LIMIT, candidate=CLAUDE_FIRST)
        assert requeue_transient_failed() == 1
        assert self.next_candidate() == OTHER_SECOND

        self.lap(VENUE_LIMIT, candidate=OTHER_SECOND)

        assert requeue_transient_failed() == 0
        self.task.refresh_from_db()
        assert self.task.status == Task.Status.FAILED
        assert HALT_STAMP in self.task.execution_reason
        assert halted_retry_signals().signals
        assert not DeferredQuestion.objects.exists()
