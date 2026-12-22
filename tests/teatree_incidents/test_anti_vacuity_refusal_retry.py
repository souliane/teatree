import itertools

from django.test import TestCase

from teatree.agents.attempt_recorder import record_result_envelope
from teatree.agents.harness_dispatch import _skill_route_selection
from teatree.agents.phase_blocks import phase_specific_lines
from teatree.agents.review_context_recorder import anti_vacuity_gap
from teatree.core.factory.halted_retries import halted_retry_signals
from teatree.core.modelkit.task_failure_taxonomy import HALT_STAMP
from teatree.core.models import DeferredQuestion, ReviewVerdict, Session, Task, TaskAttempt, Ticket
from teatree.core.models.ticket_evidence import recorded_anti_vacuity_attestation
from teatree.incidents.route_fallback import route_sweep
from teatree.loop.transient_requeue import requeue_transient_failed
from tests._routed_dispatch_kit import admit_route_fallback_loop
from tests.teatree_agents.test_anti_vacuity_brief import _AnAuthorTicketWithAShippableDiff, _envelope
from tests.teatree_incidents.test_route_fallback import _RouteFallbackCase

CORRECTIVE_MARKER = "[auto-corrective-retry]"
MISSING_BLOCK = anti_vacuity_gap(None)
MALFORMED_BLOCK = anti_vacuity_gap({"ac_coverage": "mapped", "revert_fix_red": "ran the revert"})
HEAD_BINDING_REFUSED = (
    "anti-vacuity head binding recording refused: ticket has no dispatch worktree to bind to a head SHA"
)
RUBRIC_NOTE = f"{CORRECTIVE_MARKER} Your rubric grades were refused (malformed rubric_grades: criterion #7 changed)."
_ticket_numbers = itertools.count(1)


class _ARefusedSelfReview(TestCase):
    def setUp(self) -> None:
        admit_route_fallback_loop()
        self.ticket = Ticket.objects.create(
            issue_url=f"https://example.invalid/work_items/{next(_ticket_numbers)}",
            overlay="t3-teatree",
            role=Ticket.Role.AUTHOR,
            state=Ticket.State.WORK_STARTED,
        )
        self.task = Task.objects.create(
            ticket=self.ticket, session=Session.objects.create(ticket=self.ticket), phase="reviewing"
        )

    def refused(self, error: str) -> Task:
        task = Task.objects.get(pk=self.task.pk)
        task.claim(claimed_by="loop-slot")
        TaskAttempt.objects.create(task=task, exit_code=1, error=error)
        task.fail(reason=error, by_holder=True)
        return Task.objects.get(pk=task.pk)

    def reopened(self) -> Task:
        assert requeue_transient_failed() == 1
        return Task.objects.get(pk=self.task.pk)

    def not_reopened_and_held(self) -> Task:
        assert requeue_transient_failed() == 0
        task = Task.objects.get(pk=self.task.pk)
        assert task.status == Task.Status.FAILED
        assert HALT_STAMP in task.execution_reason
        return task


class TestTheCorrectiveNoteNamesTheBlockTheReviewerOmitted(_ARefusedSelfReview):
    def _assert_the_note_teaches_the_block(self, refusal: str) -> None:
        self.refused(refusal)

        note = self.reopened().execution_reason

        assert CORRECTIVE_MARKER in note
        assert refusal in note
        for key in ("ac_coverage", "proven_tests", "no_new_tests"):
            assert f"`{key}`" in note or f'"{key}"' in note
        assert '"anti_vacuity": {"ac_coverage": "<one string' in note
        assert '"proven_tests": ["<path/to/test_file.py::TestClass::test_name>"]' in note
        assert "an empty `proven_tests` with `no_new_tests` true" in note

    def test_a_missing_block_gets_the_block_with_its_keys_example_and_no_new_tests_rule(self) -> None:
        self._assert_the_note_teaches_the_block(MISSING_BLOCK)

    def test_a_malformed_block_gets_the_same_note(self) -> None:
        self._assert_the_note_teaches_the_block(MALFORMED_BLOCK)

    def test_the_note_and_the_reviewing_brief_state_the_block_in_the_same_lines(self) -> None:
        self.refused(MISSING_BLOCK)
        note = self.reopened().execution_reason
        brief = list(phase_specific_lines(Task.objects.get(pk=self.task.pk), []))
        first = next(index for index, line in enumerate(brief) if line.startswith("Return `anti_vacuity` with exactly"))
        last = next(index for index, line in enumerate(brief) if line.startswith("Only those three keys are read"))

        block = brief[first : last + 1]

        assert len(block) > 1
        for line in block:
            assert line in note


class TestAMissingBlockEarnsTwoCorrectionsThenAVisibleHold(_ARefusedSelfReview):
    def test_the_second_identical_refusal_is_corrected_again_and_the_third_is_held(self) -> None:
        self.refused(MISSING_BLOCK)
        assert self.reopened().execution_reason.count(CORRECTIVE_MARKER) == 1

        self.refused(MISSING_BLOCK)
        assert self.reopened().execution_reason.count(CORRECTIVE_MARKER) == 2

        self.refused(MISSING_BLOCK)
        held = self.not_reopened_and_held()

        assert held.execution_reason.count(CORRECTIVE_MARKER) == 2
        assert requeue_transient_failed() == 0

    def test_the_hold_is_a_health_row_that_names_the_missing_block_and_asks_nobody(self) -> None:
        for _ in range(2):
            self.refused(MISSING_BLOCK)
            self.reopened()
        self.refused(MISSING_BLOCK)

        self.not_reopened_and_held()

        (signal,) = halted_retry_signals().signals
        assert "missing anti_vacuity" in signal.summary
        assert "ac_coverage" in signal.summary
        assert not DeferredQuestion.objects.exists()

    def test_the_hold_routes_to_no_other_task_and_records_no_verdict(self) -> None:
        for _ in range(2):
            self.refused(MISSING_BLOCK)
            self.reopened()
        self.refused(MISSING_BLOCK)

        self.not_reopened_and_held()

        assert list(self.ticket.tasks.values_list("pk", flat=True)) == [self.task.pk]
        assert not ReviewVerdict.objects.exists()

    def test_a_correction_spent_on_another_refusal_does_not_cost_this_one_its_notes(self) -> None:
        Task.objects.filter(pk=self.task.pk).update(execution_reason=RUBRIC_NOTE)
        self.refused(MISSING_BLOCK)

        reason = self.reopened().execution_reason

        assert reason.count(CORRECTIVE_MARKER) == 2
        assert reason.startswith(RUBRIC_NOTE)
        assert "an empty `proven_tests` with `no_new_tests` true" in reason

    def test_a_valid_block_is_accepted_by_the_producer_as_before(self) -> None:
        block = {"ac_coverage": "each criterion maps to a test", "proven_tests": ["tests/test_x.py::test_y"]}

        assert anti_vacuity_gap(block) == ""
        assert anti_vacuity_gap({"ac_coverage": "no tests", "proven_tests": [], "no_new_tests": True}) == ""
        assert anti_vacuity_gap(None) == MISSING_BLOCK


class TestOtherRefusalsKeepTheirOwnBound(_ARefusedSelfReview):
    def test_the_head_binding_refusal_stays_outside_the_retry(self) -> None:
        self.refused(HEAD_BINDING_REFUSED)

        self.not_reopened_and_held()

    def test_another_review_envelope_refusal_earns_one_correction_then_is_held(self) -> None:
        refusal = "Agent result contains unexpected keys: bogus"
        self.refused(refusal)
        assert self.reopened().execution_reason.count(CORRECTIVE_MARKER) == 1

        self.refused(refusal)

        held = self.not_reopened_and_held()
        assert held.execution_reason.count(CORRECTIVE_MARKER) == 1


class TestAMissingBlockIsCorrectedOnItsOwnRouteCandidate(_RouteFallbackCase):
    def setUp(self) -> None:
        super().setUp()
        Task.objects.filter(pk=self.task.pk).update(phase="reviewing")
        self.task.refresh_from_db()

    def test_the_route_sweep_leaves_the_refusal_to_the_correction_on_the_same_candidate(self) -> None:
        attempt = self._failed_attempt(MISSING_BLOCK, candidate=0)
        self._fail_task()

        assert route_sweep(self.task, attempt, _skill_route_selection) is None
        assert requeue_transient_failed() == 1

        self.task.refresh_from_db()
        assert self.task.status == Task.Status.PENDING
        assert "an empty `proven_tests` with `no_new_tests` true" in self.task.execution_reason
        assert self._dispatch().route_candidate_index == 0

    def test_the_second_refusal_is_corrected_on_that_candidate_again_and_the_third_is_held(self) -> None:
        for expected_markers in (1, 2):
            self._failed_attempt(MISSING_BLOCK, candidate=0)
            self._fail_task()
            assert requeue_transient_failed() == 1
            self.task.refresh_from_db()
            assert self.task.execution_reason.count(CORRECTIVE_MARKER) == expected_markers
            assert self._dispatch().route_candidate_index == 0
            self.task.claim(claimed_by="loop-slot")

        self._failed_attempt(MISSING_BLOCK, candidate=0)
        self._fail_task()

        assert requeue_transient_failed() == 0
        assert HALT_STAMP in Task.objects.get(pk=self.task.pk).execution_reason


class TestAMissingBlockIsRecordedWithAWarningNotRetried(_AnAuthorTicketWithAShippableDiff):
    def setUp(self) -> None:
        super().setUp()
        admit_route_fallback_loop()
        self.envelope = _envelope({}, self.head)
        del self.envelope["anti_vacuity"]

    def test_the_review_is_recorded_once_and_no_proof_is_attested(self) -> None:
        task = self.reviewing_task()
        attempt = record_result_envelope(task, self.envelope, phase="reviewing")

        assert attempt.error == ""
        assert requeue_transient_failed() == 0
        assert Task.objects.get(pk=task.pk).status == Task.Status.COMPLETED
        self.ticket.refresh_from_db()
        assert "anti-vacuity proof not recorded" in self.ticket.context
        assert recorded_anti_vacuity_attestation(self.ticket, self.head) == {}
