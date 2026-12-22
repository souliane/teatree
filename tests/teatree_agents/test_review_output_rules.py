import asyncio
import contextlib
import json
import re
import tempfile
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.agents._runner_options import _build_options
from teatree.agents.attempt_recorder import record_result_envelope
from teatree.agents.envelope_refusal import MALFORMED_RUBRIC_GRADES_PREFIX
from teatree.agents.phase_blocks import phase_specific_lines
from teatree.agents.result_schema_review import REVIEW_VERDICT_SCHEMA_PROPERTY
from teatree.agents.review_output_check import ReviewOutputCheck
from teatree.agents.runner_result import parse_result
from teatree.core.gates.rubric_gate import RubricNotSatisfiedError, check_rubric_satisfied
from teatree.core.models import (
    AutoReviewDispatch,
    PullRequest,
    ReviewVerdict,
    Rubric,
    RubricCriterion,
    RubricError,
    Session,
    Task,
    TaskAttempt,
    Ticket,
    rubric_grading_rules,
)
from teatree.core.models.finding_standard import PLANNING_BASIS
from teatree.core.models.rubric import criterion_text_hash
from teatree.core.models.rubric_phase_criteria import PHASE_CRITERIA
from teatree.core.review import comment_checks
from teatree.core.review.nit_lane import NitReceipt

if TYPE_CHECKING:
    from claude_agent_sdk.types import HookContext, StopHookInput

SLUG = "souliane/teatree"
PR_ID = 2241
HEAD = "3c7e1a95f0b482d6e13470ac95bd28ef6104a7b9"
PR_URL = f"https://github.com/{SLUG}/pull/{PR_ID}"
REVIEWER = "cold-reviewer-agent"
CITATION = "unit: tests/teatree_agents/test_review_output_rules.py"
CRITERIA = ["GET /x answers 404 for an unknown route", "POST /y rejects an empty body with 422"]
LONG_NIT = " ".join(["tidy"] * (comment_checks.COLLEAGUE_PROSE_CAP_WORDS + 10))
SHORT_NIT = "rename the helper"


def reviewing_task(criteria: Sequence[str] = CRITERIA) -> tuple[Ticket, Task]:
    ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
    PullRequest.objects.create(ticket=ticket, overlay="t3-teatree", url=PR_URL, repo=SLUG, iid=str(PR_ID))
    Rubric.populate(ticket, list(criteria))
    dispatch = AutoReviewDispatch.enqueue(slug=SLUG, pr_id=PR_ID, head_sha=HEAD, pr_url=PR_URL, overlay="teatree")
    assert dispatch is not None
    task = dispatch.task
    task.claim(claimed_by="headless-reviewer")
    return ticket, Task.objects.get(pk=task.pk)


def passing_grades(criteria: Sequence[str] = CRITERIA) -> list[dict[str, object]]:
    return [
        {"ordinal": ordinal, "status": "pass", "rationale": CITATION, "text_hash": criterion_text_hash(text)}
        for ordinal, text in enumerate(criteria)
    ]


def review_reply(*, grades: Sequence[object], nit: str | None = None, verdict: str = "merge_safe") -> str:
    findings = [{"severity": "nit", "kind": "nit", "summary": nit, "file": "a.py", "line": 2}] if nit else []
    return json.dumps(
        {
            "summary": "Independent cold review of the pull request.",
            "review_verdict": {
                "verdict": verdict,
                "reviewed_sha": HEAD,
                "reviewer_identity": REVIEWER,
                "gh_verify_result": "green",
                "blast_class": "logic",
                "findings": findings,
                "rubric_grades": list(grades),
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
    )


@contextlib.contextmanager
def nit_publication_stubbed() -> Iterator[None]:
    with (
        patch("teatree.core.gates.privacy_gate.overlay_privacy_rules", return_value=([], [])),
        patch("teatree.core.gates.privacy_gate._registered_overlay_rules_union", return_value=([], [])),
        patch("teatree.core.gates.merge_critic_arm._reviewed_pr_is_current", return_value=True),
        patch("teatree.core.review.nit_publish.get_overlay_for_ticket", return_value=object()),
        patch("teatree.core.review.nit_publish.get_backend_provider") as provider,
        patch(
            "teatree.core.review.nit_publish.track_nits",
            return_value=NitReceipt(("thread-1",), HEAD),
        ),
    ):
        provider.return_value.get_code_host_for_url.return_value = object()
        yield


def assistant_entry(text: str) -> str:
    return json.dumps(
        {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": text}]}}
    )


class ScriptedAgent:
    """Speaks each reply in turn, tries to end its turn, and carries on only when the armed Stop hook blocks it."""

    def __init__(self, task: Task, directory: Path) -> None:
        options = _build_options(task, "ctx", phase="reviewing", skills=[])
        assert options.hooks is not None
        self.stop = options.hooks["Stop"][0].hooks[0]
        self.transcript = directory / "transcript.jsonl"
        self.spoken: list[str] = []
        self.blocks: list[dict[str, Any]] = []

    def run(self, replies: Sequence[str]) -> None:
        for reply in replies:
            self.spoken.append(reply)
            self.transcript.write_text("\n".join(assistant_entry(text) for text in self.spoken), encoding="utf-8")
            hook_input = cast(
                "StopHookInput",
                {
                    "hook_event_name": "Stop",
                    "session_id": "s1",
                    "transcript_path": str(self.transcript),
                    "cwd": ".",
                    "stop_hook_active": bool(self.blocks),
                },
            )
            verdict = asyncio.run(self.stop(hook_input, None, cast("HookContext", object())))
            if not verdict:
                return
            self.blocks.append(cast("dict[str, Any]", verdict))

    def final_result(self) -> dict[str, Any]:
        return cast("dict[str, Any]", parse_result("\n".join(self.spoken)))


class _ReviewingFixture(TestCase):
    criteria: Sequence[str] = CRITERIA

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.ticket, self.task = self.make_reviewing_task()

    def make_reviewing_task(self) -> tuple[Ticket, Task]:
        return reviewing_task(self.criteria)

    def brief(self) -> str:
        return "\n".join(phase_specific_lines(self.task, []))

    def agent_replies(self, *replies: str) -> tuple[ScriptedAgent, TaskAttempt]:
        agent = ScriptedAgent(self.task, self.directory)
        agent.run(replies)
        with nit_publication_stubbed(), self.captureOnCommitCallbacks(execute=True):
            attempt = record_result_envelope(self.task, agent.final_result(), phase="reviewing")
        return agent, attempt


class TestTheReviewingBriefStatesTheCommentLimits(_ReviewingFixture):
    def stated_word_limit(self) -> int:
        stated = re.search(r"paragraphs and (\d+) words", self.brief())
        assert stated is not None
        return int(stated[1])

    def recorded_kinds_for_a_nit_of(self, words: int) -> list[str]:
        self.agent_replies(review_reply(grades=passing_grades(), nit=" ".join(["tidy"] * words)))
        recorded = ReviewVerdict.objects.get(ticket=self.ticket, pr_id=PR_ID)
        return [finding.kind for finding in recorded.structured_findings]

    def test_a_nit_of_exactly_the_stated_length_is_posted_as_a_nit(self) -> None:
        with patch.object(comment_checks, "COLLEAGUE_PROSE_CAP_WORDS", 123):
            assert self.recorded_kinds_for_a_nit_of(self.stated_word_limit()) == ["nit"]

    def test_a_nit_one_word_over_the_stated_length_is_recorded_as_a_note(self) -> None:
        with patch.object(comment_checks, "COLLEAGUE_PROSE_CAP_WORDS", 123):
            assert self.recorded_kinds_for_a_nit_of(self.stated_word_limit() + 1) == ["note"]


class TestTheGradingBriefStatesTheGradeShapeAndTheRationaleRule(_ReviewingFixture):
    def test_the_brief_carries_the_sentence_the_grade_refusal_is_raised_with(self) -> None:
        criterion = RubricCriterion.objects.get(rubric__ticket=self.ticket, ordinal=0)
        with pytest.raises(RubricError) as refused:
            criterion.record_grade(status="pass", grader_identity=REVIEWER, reviewed_sha=HEAD, rationale="")

        brief = self.brief()

        assert str(refused.value) in brief
        assert '"ordinal": <int>' in brief
        assert '"status": "pass"|"fail"' in brief
        assert '"rationale"' in brief

    def test_changing_the_rule_changes_the_brief_the_refusal_and_the_return_together(self) -> None:
        uncited = [{**passing_grades()[0], "rationale": ""}, passing_grades()[1]]
        criterion = RubricCriterion.objects.get(rubric__ticket=self.ticket, ordinal=0)

        with patch.object(rubric_grading_rules, "PASSED_GRADE_RATIONALE_RULE", "cite the proving test by node id"):
            brief = self.brief()
            agent, _ = self.agent_replies(review_reply(grades=uncited))
            with pytest.raises(RubricError) as refused:
                criterion.record_grade(status="pass", grader_identity=REVIEWER, reviewed_sha=HEAD, rationale="")

        assert "cite the proving test by node id" in brief
        assert "cite the proving test by node id" in agent.blocks[0]["reason"]
        assert str(refused.value) == "cite the proving test by node id"


class TestAReviewCommentTheRecorderDemotesIsNotSentBack(_ReviewingFixture):
    def test_an_over_long_nit_is_recorded_as_a_note_and_the_turn_is_not_returned(self) -> None:
        agent, attempt = self.agent_replies(review_reply(grades=passing_grades(), nit=LONG_NIT))

        assert agent.blocks == []
        assert attempt.error == ""
        recorded = ReviewVerdict.objects.get(ticket=self.ticket, pr_id=PR_ID)
        assert [finding.kind for finding in recorded.structured_findings] == ["note"]


class TestAMalformedGradeSetIsSentBackOnce(_ReviewingFixture):
    def assert_returned_once_naming(self, malformed: Sequence[object], rule: str) -> None:
        agent, attempt = self.agent_replies(review_reply(grades=malformed), review_reply(grades=passing_grades()))

        assert len(agent.blocks) == 1
        assert rule in agent.blocks[0]["reason"]
        assert attempt.error == ""

    def test_a_pass_without_a_rationale_is_returned_and_the_corrected_set_is_recorded(self) -> None:
        self.assert_returned_once_naming(
            [{**passing_grades()[0], "rationale": ""}, passing_grades()[1]], "a PASS needs a rationale"
        )

        statuses = list(RubricCriterion.objects.filter(rubric__ticket=self.ticket).values_list("status", flat=True))
        assert statuses == ["pass", "pass"]

    def test_a_grade_for_a_criterion_the_rubric_does_not_have_is_returned_with_the_ordinal_named(self) -> None:
        self.assert_returned_once_naming(
            [*passing_grades(), {"ordinal": 7, "status": "pass", "rationale": CITATION}], "no criterion with ordinal 7"
        )

    def test_a_grade_that_is_not_an_object_is_returned_with_the_shape_named(self) -> None:
        self.assert_returned_once_naming(
            [passing_grades()[0], "the second criterion passes"], "each grade must be an object"
        )

    def test_a_merge_safe_verdict_over_a_fail_grade_is_recorded_as_a_hold_without_being_returned(self) -> None:
        failing = [
            passing_grades()[0],
            {**passing_grades()[1], "status": "fail", "rationale": "the second route answers 200"},
        ]

        agent, attempt = self.agent_replies(review_reply(grades=failing))

        assert rubric_grading_rules.MERGE_SAFE_OVER_FAIL_RULE in self.brief()
        assert agent.blocks == []
        assert attempt.error == ""
        assert ReviewVerdict.objects.get(ticket=self.ticket, pr_id=PR_ID).verdict == ReviewVerdict.Verdict.HOLD

    def test_two_violations_fail_the_task_with_the_rule_named_and_record_nothing(self) -> None:
        uncited = [{**passing_grades()[0], "rationale": ""}, passing_grades()[1]]

        agent, attempt = self.agent_replies(review_reply(grades=uncited), review_reply(grades=uncited))

        assert len(agent.blocks) == 1
        assert attempt.error.startswith(MALFORMED_RUBRIC_GRADES_PREFIX)
        assert "a PASS needs a rationale" in attempt.error
        assert not ReviewVerdict.objects.filter(ticket=self.ticket, pr_id=PR_ID).exists()


class TestAMergeSafeVerdictTheRecorderHoldsIsNotSentBack(_ReviewingFixture):
    criteria = (PHASE_CRITERIA["planning"], *CRITERIA)

    def failing(self, *ordinals: int) -> list[dict[str, object]]:
        return [
            {**grade, "status": "fail", "rationale": "unmet"} if ordinal in ordinals else grade
            for ordinal, grade in enumerate(passing_grades(self.criteria))
        ]

    def test_fail_grades_only_on_plan_rows_are_recorded_as_a_planning_hold_with_no_return(self) -> None:
        agent, attempt = self.agent_replies(review_reply(grades=self.failing(0)))

        assert agent.blocks == []
        assert attempt.error == ""
        recorded = ReviewVerdict.objects.get(ticket=self.ticket, pr_id=PR_ID)
        assert recorded.verdict == ReviewVerdict.Verdict.HOLD
        assert [finding.basis for finding in recorded.structured_findings] == [PLANNING_BASIS]

    def test_fail_grades_on_code_rows_are_recorded_as_a_hold_on_the_first_answer_with_no_return(self) -> None:
        agent, attempt = self.agent_replies(review_reply(grades=self.failing(1)))

        assert agent.blocks == []
        assert attempt.error == ""
        recorded = ReviewVerdict.objects.get(ticket=self.ticket, pr_id=PR_ID)
        assert recorded.verdict == ReviewVerdict.Verdict.HOLD
        assert [finding.kind for finding in recorded.structured_findings] == ["blocking"]


class TestTheGradingBriefStatesTheHoldLadderAndTheCountRule(_ReviewingFixture):
    def test_each_line_comes_from_its_named_constant(self) -> None:
        assert rubric_grading_rules.MERGE_SAFE_OVER_FAIL_LADDER in self.brief()
        assert rubric_grading_rules.QUOTED_COUNT_RULE in self.brief()

        with (
            patch.object(rubric_grading_rules, "MERGE_SAFE_OVER_FAIL_LADDER", "plan rows hold, the rest come back"),
            patch.object(rubric_grading_rules, "QUOTED_COUNT_RULE", "count with the gate at the graded head"),
        ):
            brief = self.brief()

        assert "plan rows hold, the rest come back" in brief
        assert "count with the gate at the graded head" in brief


class TestOutputThatAlreadySatisfiesTheRulesGetsNoExtraRound(_ReviewingFixture):
    def test_a_compliant_set_is_recorded_without_the_turn_being_sent_back(self) -> None:
        agent, attempt = self.agent_replies(review_reply(grades=passing_grades(), nit=SHORT_NIT))

        assert agent.blocks == []
        assert attempt.error == ""
        assert ReviewVerdict.objects.filter(ticket=self.ticket, pr_id=PR_ID).exists()


def grades_beside_the_verdict(reply: str) -> dict[str, Any]:
    result = json.loads(reply)
    result["rubric_grades"] = result["review_verdict"].pop("rubric_grades")
    return result


class TestAResultTheRecorderNormalizesIsNotSentBack(_ReviewingFixture):
    def test_grades_returned_beside_the_verdict_are_recorded_and_not_sent_back(self) -> None:
        agent, attempt = self.agent_replies(
            json.dumps(grades_beside_the_verdict(review_reply(grades=passing_grades())))
        )

        assert agent.blocks == []
        assert attempt.error == ""
        assert ReviewVerdict.objects.filter(ticket=self.ticket, pr_id=PR_ID).exists()

    def test_grades_returned_beside_the_verdict_are_held_to_the_grading_rules_all_the_same(self) -> None:
        uncited = [{**passing_grades()[0], "rationale": ""}, passing_grades()[1]]

        agent, attempt = self.agent_replies(
            json.dumps(grades_beside_the_verdict(review_reply(grades=uncited))),
            json.dumps(grades_beside_the_verdict(review_reply(grades=passing_grades()))),
        )

        assert len(agent.blocks) == 1
        assert "a PASS needs a rationale" in agent.blocks[0]["reason"]
        assert attempt.error == ""


def task_reviewing_no_pull_request(role: str, criteria: Sequence[str] = CRITERIA) -> tuple[Ticket, Task]:
    ticket = Ticket.objects.create(overlay="t3-teatree", role=role)
    Rubric.populate(ticket, list(criteria))
    task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="reviewing")
    task.claim(claimed_by="self-reviewer")
    return ticket, Task.objects.get(pk=task.pk)


class TestAPrePrSelfReviewIsSentBackOnlyForWhatTheRecorderChecksIt(_ReviewingFixture):
    def make_reviewing_task(self) -> tuple[Ticket, Task]:
        return task_reviewing_no_pull_request(Ticket.Role.AUTHOR, self.criteria)

    def test_a_result_the_recorder_records_without_its_checks_is_not_sent_back(self) -> None:
        uncited = [{**passing_grades()[0], "rationale": ""}, passing_grades()[1]]

        agent, attempt = self.agent_replies(review_reply(grades=uncited))

        assert agent.blocks == []
        assert attempt.error == ""

    def test_a_row_left_ungraded_is_sent_back_once_and_recorded_when_graded(self) -> None:
        agent, attempt = self.agent_replies(
            review_reply(grades=passing_grades()[:1]), review_reply(grades=passing_grades())
        )

        assert len(agent.blocks) == 1
        assert "ungraded" in agent.blocks[0]["reason"]
        assert attempt.error == ""

    def test_grades_returned_beside_the_verdict_are_not_sent_back(self) -> None:
        agent, attempt = self.agent_replies(
            json.dumps(grades_beside_the_verdict(review_reply(grades=passing_grades())))
        )

        assert agent.blocks == []
        assert attempt.error == ""


class TestAnE2eOnlyRowIsDeferredBeforeTheMergeRequestOpens(_ReviewingFixture):
    def make_reviewing_task(self) -> tuple[Ticket, Task]:
        return task_reviewing_no_pull_request(Ticket.Role.AUTHOR, self.criteria)

    def test_the_pre_pr_brief_states_that_an_e2e_only_row_is_deferred_never_fail(self) -> None:
        assert rubric_grading_rules.DEFERRED_ROW_RULE in self.brief()

    def test_a_merge_safe_verdict_with_the_e2e_only_row_deferred_is_recorded_without_a_return(self) -> None:
        deferred = [
            {**passing_grades()[0], "status": rubric_grading_rules.GRADE_DEFERRED, "rationale": ""},
            passing_grades()[1],
        ]

        agent, attempt = self.agent_replies(review_reply(grades=deferred))

        assert agent.blocks == []
        assert attempt.error == ""
        with pytest.raises(RubricNotSatisfiedError, match="#0"):
            check_rubric_satisfied(self.ticket, HEAD, transition="merge")


class TestAMergeRequestDescriptionRowIsDeferredBeforeTheMergeRequestOpens(_ReviewingFixture):
    criteria: Sequence[str] = (*CRITERIA, "The merge request description names the ticket and lists its open questions")

    def make_reviewing_task(self) -> tuple[Ticket, Task]:
        return task_reviewing_no_pull_request(Ticket.Role.AUTHOR, self.criteria)

    def test_a_description_row_left_ungraded_is_sent_back_once_with_the_deferred_answer_and_recorded_when_deferred(
        self,
    ) -> None:
        deferred_description_row = {"ordinal": 2, "status": rubric_grading_rules.GRADE_DEFERRED, "rationale": ""}

        agent, attempt = self.agent_replies(
            review_reply(grades=passing_grades()), review_reply(grades=[*passing_grades(), deferred_description_row])
        )

        assert len(agent.blocks) == 1
        assert rubric_grading_rules.DEFERRED_ROW_RULE in agent.blocks[0]["reason"]
        assert attempt.error == ""


def test_the_result_schema_offers_every_answer_the_grading_rules_define_and_no_other() -> None:
    row = REVIEW_VERDICT_SCHEMA_PROPERTY["properties"]["rubric_grades"]["items"]

    assert row["properties"]["status"]["enum"] == list(rubric_grading_rules.GRADE_ANSWERS)
    assert rubric_grading_rules.GRADE_DEFERRED in rubric_grading_rules.GRADE_ANSWERS


class TestADeferredGradeOnAnOpenMergeRequestIsReturned(_ReviewingFixture):
    def test_a_deferred_row_is_sent_back_once_a_merge_request_exists(self) -> None:
        deferred = [
            {**passing_grades()[0], "status": rubric_grading_rules.GRADE_DEFERRED, "rationale": ""},
            passing_grades()[1],
        ]

        agent, attempt = self.agent_replies(review_reply(grades=deferred))

        assert len(agent.blocks) == 1
        assert attempt.error.startswith(MALFORMED_RUBRIC_GRADES_PREFIX)


class TestAReviewAnswerableForNoPullRequestIsNotArmed(_ReviewingFixture):
    def make_reviewing_task(self) -> tuple[Ticket, Task]:
        return task_reviewing_no_pull_request(Ticket.Role.REVIEWER, self.criteria)

    def test_the_recorder_refuses_it_for_a_reason_no_grade_corrects(self) -> None:
        assert ReviewOutputCheck.for_task(self.task, phase="reviewing") is None


class TestAResultWithoutAVerdictIsNoViolation(_ReviewingFixture):
    def test_a_venue_limit_hand_back_is_left_to_the_recorder(self) -> None:
        check = ReviewOutputCheck.for_task(self.task, phase="reviewing")
        assert check is not None

        hand_back = {"summary": "cannot read CI here", "review_venue_limit": {"limits": ["ci_unreadable"]}}

        assert check.refusal(hand_back) == ""

    def test_a_phase_that_records_no_verdict_arms_no_check_without_a_query(self) -> None:
        with self.assertNumQueries(0):
            assert ReviewOutputCheck.for_task(self.task, phase="coding") is None
