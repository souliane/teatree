import re

from django.test import TestCase

from teatree.agents.attempt_recorder import record_result_envelope
from teatree.agents.dispatch_preflight import rubric_brief_lines
from teatree.agents.envelope_contract import corrective_instruction
from teatree.agents.envelope_refusal import MALFORMED_RUBRIC_GRADES_PREFIX
from teatree.agents.phase_blocks import phase_specific_lines
from teatree.agents.prompt import build_task_prompt
from teatree.core.factory.halted_retries import halted_retry_signals
from teatree.core.modelkit.task_failure_taxonomy import HALT_STAMP, FailureKind, classify_failure
from teatree.core.models import (
    AutoReviewDispatch,
    DeferredQuestion,
    PullRequest,
    ReviewVerdict,
    Rubric,
    Session,
    Task,
    Ticket,
)
from teatree.loop.transient_requeue import requeue_transient_failed
from tests._routed_dispatch_kit import admit_route_fallback_loop

CORRECTIVE_MARKER = "[auto-corrective-retry]"
REGRADE_INSTRUCTION = (
    "Grade every criterion listed under TICKET RUBRIC as it reads now, then return the whole rubric_grades array"
)
STORED_REFUSALS = (
    (
        "malformed rubric_grades: criterion #7 changed since it was graded: "
        "the grade is for text 88cb0fe421b9, the rubric holds d564b11d7e10"
    ),
    (
        "malformed rubric_grades: criterion #9 changed since it was graded: "
        "the grade is for text 7efb66d56642, the rubric holds 4f805a3e433d"
    ),
)
STALE_GRADE = "differs from stored criterion text_hash"

SLUG = "souliane/teatree"
PR_ID = 2241
HEAD = "3c7e1a95f0b482d6e13470ac95bd28ef6104a7b9"
PR_URL = f"https://github.com/{SLUG}/pull/{PR_ID}"
CITATION = "unit: tests/teatree_agents/test_rubric_grade_refusal.py"
CRITERIA = [
    "GET /x answers 404 for an unknown route",
    "POST /y rejects an empty body with 422",
    "DELETE /z answers 204 for a known id",
]
RESTATED = [
    CRITERIA[0],
    "POST /y answers 422 and names the empty field for an empty body",
    "DELETE /z answers 204, and a second DELETE of that id answers 404",
]
RESTATED_AGAIN = [
    CRITERIA[0],
    "POST /y answers 422 and lists every missing field for an empty body",
    "DELETE /z answers 204, and a second DELETE of that id answers 410",
]
LISTED_HASH = re.compile(r"^\s+#(\d+) .*\[text_hash ([0-9a-f]{32})\]$", re.MULTILINE)


def listed_hashes(task: Task) -> dict[int, str]:
    listing = "\n".join(rubric_brief_lines(task))
    return {int(ordinal): text_hash for ordinal, text_hash in LISTED_HASH.findall(listing)}


def reviewing_envelope(hashes: dict[int, str]) -> dict[str, object]:
    grades = [
        {"ordinal": ordinal, "status": "pass", "rationale": CITATION, "text_hash": text_hash}
        for ordinal, text_hash in hashes.items()
    ]
    return {
        "summary": "Independent cold review of the pull request.",
        "review_verdict": {
            "verdict": "merge_safe",
            "reviewed_sha": HEAD,
            "reviewer_identity": "cold-reviewer-agent",
            "gh_verify_result": "green",
            "blast_class": "logic",
            "findings": [],
            "rubric_grades": grades,
        },
        "review_context": {
            "work_item": PR_URL,
            "documents": ["specs/reviewed-requirements.md"],
            "analysis": "Compared the diff and acceptance criteria to the downloaded requirements.",
        },
        "anti_vacuity": {
            "ac_coverage": "Every acceptance criterion maps to a rubric test.",
            "proven_tests": ["tests/test_routes.py::test_x"],
            "no_new_tests": False,
        },
    }


class TestARefusedRubricGradeIsNamedASchemaRefusal(TestCase):
    def test_the_stored_live_refusals_and_any_tail_after_the_producers_prefix_are_schema_invalid(self) -> None:
        tails = ("criteria #2 of ticket 7 are ungraded", "your verdict is merge_safe but you graded criteria #1 FAIL")

        for refusal in (*STORED_REFUSALS, *(MALFORMED_RUBRIC_GRADES_PREFIX + tail for tail in tails)):
            with self.subTest(refusal=refusal):
                assert classify_failure(refusal) == FailureKind.RESULT_SCHEMA_INVALID

    def test_the_prefix_wins_over_a_failure_marker_its_own_tail_quotes(self) -> None:
        for quoted in ("stuck_loop: lease lost", "api_credit: exhausted"):
            with self.subTest(quoted=quoted):
                refusal = f"{MALFORMED_RUBRIC_GRADES_PREFIX}criterion #1 changed since it was graded: {quoted}"

                assert classify_failure(refusal) == FailureKind.RESULT_SCHEMA_INVALID

    def test_an_error_that_only_quotes_the_prefix_keeps_its_own_kind(self) -> None:
        assert classify_failure(f"stuck_loop: lease lost; {STORED_REFUSALS[0]}") == FailureKind.LEASE_LOST


class _RestatedMidReview(TestCase):
    def setUp(self) -> None:
        admit_route_fallback_loop()
        self.ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        PullRequest.objects.create(ticket=self.ticket, overlay="t3-teatree", url=PR_URL, repo=SLUG, iid=str(PR_ID))
        Rubric.populate(self.ticket, CRITERIA)
        dispatch = AutoReviewDispatch.enqueue(slug=SLUG, pr_id=PR_ID, head_sha=HEAD, pr_url=PR_URL, overlay="teatree")
        assert dispatch is not None
        self.task: Task = dispatch.task
        self.task.claim(claimed_by="headless-reviewer")

    def _refused_after_a_restate(self, task: Task, restated: list[str]) -> Task:
        graded_from = listed_hashes(task)
        Rubric.populate(self.ticket, restated)

        attempt = record_result_envelope(task, reviewing_envelope(graded_from), phase="reviewing")

        assert attempt.error.startswith(MALFORMED_RUBRIC_GRADES_PREFIX)
        assert STALE_GRADE in attempt.error
        return Task.objects.get(pk=task.pk)

    def _reopened_and_claimed_again(self, task: Task) -> Task:
        assert requeue_transient_failed() == 1
        task.refresh_from_db()
        task.claim(claimed_by="headless-reviewer")
        return Task.objects.get(pk=task.pk)

    def _statuses(self) -> list[str]:
        return [criterion.status for criterion in Rubric.objects.get(ticket=self.ticket).criteria.all()]


class TestAStaleGradeEarnsOneFullRegrade(_RestatedMidReview):
    def test_a_grade_missing_its_text_hash_records_neither_verdict_nor_grades(self) -> None:
        hashes = listed_hashes(self.task)
        hashes[1] = ""

        attempt = record_result_envelope(self.task, reviewing_envelope(hashes), phase="reviewing")

        assert attempt.error.startswith(MALFORMED_RUBRIC_GRADES_PREFIX)
        assert "criterion #1 requires its current text_hash" in attempt.error
        assert self._statuses() == ["pending", "pending", "pending"]
        assert not ReviewVerdict.objects.filter(slug=SLUG, pr_id=PR_ID).exists()

    def test_the_recorder_stores_the_schema_kind_and_the_sweep_reopens_the_review_once_asking_nobody(self) -> None:
        refused = self._refused_after_a_restate(self.task, RESTATED)
        asked_before = DeferredQuestion.objects.count()

        assert refused.attempts.latest("pk").failure_kind == FailureKind.RESULT_SCHEMA_INVALID
        assert refused.failure_kind == FailureKind.RESULT_SCHEMA_INVALID
        assert requeue_transient_failed() == 1

        refused.refresh_from_db()
        assert refused.status == Task.Status.PENDING
        assert CORRECTIVE_MARKER in refused.execution_reason
        assert STALE_GRADE in refused.execution_reason
        assert REGRADE_INSTRUCTION in refused.execution_reason
        assert HALT_STAMP not in refused.execution_reason
        assert DeferredQuestion.objects.count() == asked_before

    def test_the_reopened_prompt_lists_every_restated_criterion_under_its_new_hash_and_asks_for_the_whole_array(
        self,
    ) -> None:
        graded_from = listed_hashes(self.task)
        refused = self._refused_after_a_restate(self.task, RESTATED)
        assert requeue_transient_failed() == 1
        refused.refresh_from_db()

        brief = "\n".join(phase_specific_lines(refused, []))
        now_listed = listed_hashes(refused)

        assert now_listed[0] == graded_from[0]
        for ordinal in (1, 2):
            assert now_listed[ordinal] != graded_from[ordinal]
            assert RESTATED[ordinal] in brief
            assert now_listed[ordinal] in brief
            assert graded_from[ordinal] not in brief
        assert REGRADE_INSTRUCTION in build_task_prompt(refused)

    def test_a_regrade_from_the_new_listing_records_the_verdict_and_every_grade(self) -> None:
        corrected = self._reopened_and_claimed_again(self._refused_after_a_restate(self.task, RESTATED))

        attempt = record_result_envelope(corrected, reviewing_envelope(listed_hashes(corrected)), phase="reviewing")

        assert attempt.error == ""
        assert self._statuses() == ["pass", "pass", "pass"]
        assert ReviewVerdict.objects.filter(slug=SLUG, pr_id=PR_ID).exists()

    def test_a_second_refusal_on_the_corrected_task_halts_with_one_escalation(self) -> None:
        corrected = self._reopened_and_claimed_again(self._refused_after_a_restate(self.task, RESTATED))
        self._refused_after_a_restate(corrected, RESTATED_AGAIN)

        assert requeue_transient_failed() == 0
        assert requeue_transient_failed() == 0

        corrected.refresh_from_db()
        assert corrected.status == Task.Status.FAILED
        assert HALT_STAMP in corrected.execution_reason
        assert len(halted_retry_signals().signals) == 1


class TestOnlyAGradeRefusalAsksForTheWholeArray(_RestatedMidReview):
    def test_a_review_refusal_that_merely_quotes_the_prefix_gets_the_plain_correction(self) -> None:
        refusal = f"unexpected keys: verdict; {STORED_REFUSALS[0]}"
        self.task.complete_with_attempt(exit_code=1, error=refusal)

        assert requeue_transient_failed() == 1

        reopened = Task.objects.get(pk=self.task.pk)
        assert CORRECTIVE_MARKER in reopened.execution_reason
        assert refusal in reopened.execution_reason
        assert REGRADE_INSTRUCTION not in reopened.execution_reason


class TestAGradeRefusalOffTheReviewingPhase(TestCase):
    def _refused(self, phase: str) -> Task:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.WORK_STARTED)
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase=phase)
        task.claim(claimed_by="loop-slot")

        attempt = task.complete_with_attempt(exit_code=1, error=STORED_REFUSALS[0])

        assert attempt.failure_kind == FailureKind.RESULT_SCHEMA_INVALID
        return task

    def test_a_testing_task_gets_one_correction_quoting_the_refusal_and_never_the_regrade_sentence(self) -> None:
        testing = self._refused("testing")

        assert requeue_transient_failed() == 1

        testing.refresh_from_db()
        assert testing.status == Task.Status.PENDING
        assert CORRECTIVE_MARKER in testing.execution_reason
        assert STORED_REFUSALS[0] in testing.execution_reason
        assert REGRADE_INSTRUCTION not in testing.execution_reason

    def test_a_testing_task_refused_again_after_its_correction_halts(self) -> None:
        testing = self._refused("testing")
        assert requeue_transient_failed() == 1
        testing.refresh_from_db()
        testing.claim(claimed_by="loop-slot")
        testing.complete_with_attempt(exit_code=1, error=STORED_REFUSALS[0])

        assert requeue_transient_failed() == 0

        testing.refresh_from_db()
        assert testing.status == Task.Status.FAILED
        assert HALT_STAMP in testing.execution_reason

    def test_a_debugging_task_gets_one_correction_quoting_the_refusal_and_never_the_regrade_sentence(self) -> None:
        debugging = self._refused("debugging")

        assert requeue_transient_failed() == 1

        debugging.refresh_from_db()
        assert debugging.status == Task.Status.PENDING
        assert STORED_REFUSALS[0] in debugging.execution_reason
        assert corrective_instruction("debugging") not in debugging.execution_reason
        assert REGRADE_INSTRUCTION not in debugging.execution_reason
