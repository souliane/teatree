"""The reviewing recorder is the rubric's PRODUCER — the done-gate's only automatic grader.

The done-gate is unconditional: an ungraded rubric refuses the merge. Nothing in the
tree graded one automatically, so every ticketed factory PR needed a human to grade by
hand. The reviewer already IS the independent verifier the gate requires (grader !=
maker, one per dispatched head), so its returned envelope carries the grades and THIS
actor — the orchestrator, not the reviewer — stamps them.

Two properties carry the weight, and each has its own pin below. COVERAGE: a verdict
that leaves any criterion PENDING records NOTHING, because a verdict recorded over a
half-graded rubric resolves the review claim and never re-arms, leaving the head
unmergeable forever. ATOMICITY: the verdict, the claim retirement, the lock release and
the grades land in ONE transaction, so a refused grade rolls the verdict back with it.
"""

import ast
import contextlib
import inspect
import json
import re
from collections.abc import Generator, Iterator
from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from django.test import TestCase, TransactionTestCase

from teatree.agents import review_envelope_nits
from teatree.agents.attempt_recorder import AttemptUsage, record_result_envelope
from teatree.agents.envelope_refusal import MALFORMED_FIX_RECORD_PREFIX, is_recorder_refusal
from teatree.agents.live_idle import IdlePolicy
from teatree.agents.phase_blocks import phase_specific_lines
from teatree.agents.review_envelope_recorder import record_returned_review_envelope
from teatree.agents.review_verdict_brief import reviewed_heads_brief_lines
from teatree.agents.runner import run_agent
from teatree.agents.runner_refusal_feedback import refusal_follow_up
from teatree.agents.runner_stream import HarnessOutcome
from teatree.core.backend_protocols import PrOpenState
from teatree.core.gates.anti_vacuity_gate import AntiVacuityAttestationError, check_anti_vacuity_attestation
from teatree.core.gates.integration_review_gate import check_integration_review
from teatree.core.gates.review_request_state_gate import check_reviewed_state, has_review_evidence
from teatree.core.gates.rubric_gate import RubricNotSatisfiedError, check_rubric_satisfied
from teatree.core.merge.ticket_gates import assert_ticket_scoped_gates
from teatree.core.modelkit.task_failure_taxonomy import (
    REVIEW_UNRECORDABLE_PREFIX,
    FailureKind,
    is_comment_check_refusal,
    is_environmental,
)
from teatree.core.models import (
    AutoReviewDispatch,
    ClearRequest,
    ConfigSetting,
    CriticDispatch,
    Finding,
    HonestyEscalation,
    MergeClear,
    MRReviewLock,
    PullRequest,
    ReviewEvidence,
    ReviewHoldDisposition,
    ReviewVerdict,
    RoundMetric,
    Rubric,
    RubricCriterion,
    Session,
    Task,
    Ticket,
    Worktree,
)
from teatree.core.models.plan_artifact import PlanArtifact
from teatree.core.models.review_hold_disposition import HOLD_DISPOSITIONS_SHAPE
from teatree.core.models.review_target import ReviewTarget, verdict_at
from teatree.core.models.review_verdict import HeadVerdictState
from teatree.core.models.reviewer_identity import is_independent_reviewer_identity
from teatree.core.models.reviewer_lanes import assigned_reviewer_identity
from teatree.core.models.rubric import criterion_text_hash
from teatree.core.models.self_review import SelfReview
from teatree.core.models.types import AdequacySection, PlanAdequacy
from teatree.core.review.live_head import LiveHeadRead
from teatree.core.review.nit_lane import NitLaneError, NitPoint, NitReceipt
from teatree.core.review.nit_publish import has_nit_receipts
from teatree.loop.scanners.pr_sweep import PrSummary, PrSweepScanner
from teatree.loop.scanners.pr_sweep_adapters import AutoReviewTaskDispatcher, NullMergeNotifier
from teatree.loop.transient_requeue import requeue_transient_failed
from teatree.utils.pr_ref import PrRef
from tests._declared_repos import declaring, entry
from tests._own_pr_proof import proof_reads
from tests._publication_forge import publishing_to
from tests.factories import MergeAuditFactory
from tests.teatree_agents._colleague_forge import ColleagueForge
from tests.teatree_agents._sdk_fake import fake_sdk, result_message, success_stream
from tests.teatree_core._on_behalf_gate_helpers import seed_permitting_posture
from tests.teatree_core._self_review_helpers import completed_self_review_of_repos

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db


_SLUG = "souliane/teatree"
_PR_ID = 2241
_HEAD = "3c7e1a95f0b482d6e13470ac95bd28ef6104a7b9"
_FIX_HEAD = "9b4d2f6a01c83e57d9a4b1f0c27e6d58a3f19e04"
_BASE = "d" * 40
_PR_URL = f"https://gitlab.com/{_SLUG}/-/merge_requests/{_PR_ID}"
_REVIEWER = "cold-reviewer-agent"
_AGENT = "11111111-2222-3333-4444-555555555555"
_CITATION = "unit: tests/teatree_agents/test_review_envelope_recorder.py"
_AC = ["the recorder stamps every returned grade", "an ungraded criterion records nothing"]


def _planned_adequacy(criteria: list[str]) -> PlanAdequacy:
    return PlanAdequacy(
        design=AdequacySection(content="the producer records the reviewer's grades"),
        integration_seams=AdequacySection(content=["src/teatree/agents/review_envelope_recorder.py"]),
        edge_cases=AdequacySection(content=["a PR no ticket owns"]),
        test_strategy=AdequacySection(content="this module"),
        acceptance_criteria=AdequacySection(content=criteria),
    )


def _author_ticket(*, criteria: list[str] | None = _AC, pr_id: int = _PR_ID) -> Ticket:
    """The ticket the PR DELIVERS — a maker-role row the PR ledger points at.

    Distinct from the reviewing task's own ``task.ticket``, which is the reviewer-role
    row keyed by the PR url. That distinction is the whole subject of this module: the
    rubric lives on the ticket the PR delivers, so the recorder must resolve it the way
    the merge gate does rather than reach for the task's own ticket.
    """
    ticket = Ticket.objects.create(
        overlay="t3-teatree",
        state=Ticket.State.REVIEW_REQUESTED,
        short_description="Show the delivery date on the summary",
    )
    Session.objects.create(overlay="t3-teatree", ticket=ticket, agent_id=_AGENT)
    PullRequest.objects.create(
        ticket=ticket,
        overlay="t3-teatree",
        url=f"https://gitlab.com/{_SLUG}/-/merge_requests/{pr_id}",
        repo=_SLUG,
        iid=str(pr_id),
    )
    if criteria is not None:
        PlanArtifact.record(
            ticket=ticket,
            plan_text="produce the grades from the reviewing envelope",
            recorded_by="planner",
            base_sha=_BASE,
            adequacy=_planned_adequacy(criteria),
        )
    return ticket


def _reviewing_task_via_dispatch(*, pr_id: int = _PR_ID, head_sha: str = _HEAD) -> Task:
    dispatch = AutoReviewDispatch.enqueue(
        slug=_SLUG,
        pr_id=pr_id,
        head_sha=head_sha,
        pr_url=f"https://gitlab.com/{_SLUG}/-/merge_requests/{pr_id}",
        overlay="teatree",
    )
    assert dispatch is not None
    task = dispatch.task
    assert task is not None
    task.claim(claimed_by="headless-reviewer")
    return task


def _envelope(
    *,
    grades: list[dict[str, object]] | None = None,
    verdict: str = "merge_safe",
    reviewer: str = _REVIEWER,
    reviewed_sha: str = _HEAD,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "verdict": verdict,
        "reviewed_sha": reviewed_sha,
        "reviewer_identity": reviewer,
        "gh_verify_result": "green",
        "blast_class": "logic",
        "findings": [],
    }
    if grades is not None:
        payload["rubric_grades"] = grades
    return {
        "summary": "Independent cold review of the pull request.",
        "review_verdict": payload,
        "review_context": {
            "work_item": _PR_URL,
            "documents": ["specs/reviewed-requirements.md"],
            "analysis": "Compared the diff and acceptance criteria to the downloaded requirements.",
        },
        "anti_vacuity": {
            "ac_coverage": "Both acceptance criteria map to the recorder and rubric tests.",
            "proven_tests": ["tests/teatree_agents/test_review_envelope_recorder.py::test_producer"],
            "no_new_tests": False,
        },
    }


def _reviewed_heads(result: dict[str, object], repos: list[str]) -> None:
    verdict = result["review_verdict"]
    assert isinstance(verdict, dict)
    verdict["reviewed_heads"] = dict.fromkeys(repos, _HEAD)


def _envelope_with_raw_grades(payload: object) -> dict[str, object]:
    """An envelope whose ``rubric_grades`` is *payload* verbatim — the malformed-shape seam."""
    envelope = _envelope()
    verdict = envelope["review_verdict"]
    assert isinstance(verdict, dict)
    verdict["rubric_grades"] = payload
    return envelope


def _full_pass() -> list[dict[str, object]]:
    return [
        {"ordinal": ordinal, "status": "pass", "rationale": _CITATION, "text_hash": criterion_text_hash(text)}
        for ordinal, text in enumerate(_AC)
    ]


def _with_current_hashes(grades: list[dict[str, object]]) -> list[dict[str, object]]:
    rubric = Rubric.objects.order_by("-created_at").first()
    if rubric is None:
        return grades
    hashes: dict[object, str] = {row.ordinal: row.text_hash for row in rubric.criteria.all()}
    return [{**grade, "text_hash": hashes[grade["ordinal"]]} for grade in grades]


def _criteria(ticket: Ticket) -> list[RubricCriterion]:
    rubric = Rubric.objects.active_for_ticket(ticket)
    assert rubric is not None
    return list(rubric.criteria.all())


@pytest.mark.usefixtures("readable_colleague_patch")
class TestTheReviewerGradesTheRubricItVerifies(TestCase):
    def test_null_findings_refuses_without_a_traceback(self) -> None:
        ticket = _author_ticket()
        result = _envelope(grades=_full_pass())
        verdict = result["review_verdict"]
        assert isinstance(verdict, dict)
        verdict["findings"] = None

        attempt = record_result_envelope(_reviewing_task_via_dispatch(), result, phase="reviewing")

        assert is_recorder_refusal(attempt.error)
        assert "findings" in attempt.error
        assert not ReviewVerdict.objects.filter(ticket=ticket, pr_id=_PR_ID).exists()

    def test_malformed_hold_disposition_refuses_without_a_traceback(self) -> None:
        ticket = _author_ticket()
        result = _envelope(grades=_full_pass())
        verdict = result["review_verdict"]
        assert isinstance(verdict, dict)
        verdict["hold_dispositions"] = [{"points": []}]

        attempt = record_result_envelope(_reviewing_task_via_dispatch(), result, phase="reviewing")

        assert is_recorder_refusal(attempt.error)
        assert "hold_id" in attempt.error
        assert not ReviewVerdict.objects.filter(ticket=ticket, pr_id=_PR_ID).exists()

    def test_malformed_counter_reproduction_refuses_without_a_traceback(self) -> None:
        ticket = _author_ticket()
        result = _envelope(grades=_full_pass())
        verdict = result["review_verdict"]
        assert isinstance(verdict, dict)
        point = {"index": 0, "classification": "disproved_premise", "citation": "run", "counter_reproduction": "ran it"}
        verdict["hold_dispositions"] = [{"hold_id": 1, "points": [point]}]

        attempt = record_result_envelope(_reviewing_task_via_dispatch(), result, phase="reviewing")

        assert is_recorder_refusal(attempt.error)
        assert "counter_reproduction" in attempt.error
        assert not ReviewVerdict.objects.filter(ticket=ticket, pr_id=_PR_ID).exists()

    def test_unhashable_evidence_gap_refuses_without_a_traceback(self) -> None:
        ticket = _author_ticket()
        result = _envelope(grades=None, verdict="unverified")
        verdict = result["review_verdict"]
        assert isinstance(verdict, dict)
        verdict["gh_verify_result"] = "pending"
        verdict["evidence_gaps"] = [["ci_unreadable"]]
        result.pop("anti_vacuity")

        attempt = record_result_envelope(_reviewing_task_via_dispatch(), result, phase="reviewing")

        assert is_recorder_refusal(attempt.error)
        assert "evidence_gaps" in attempt.error
        assert not ReviewVerdict.objects.filter(ticket=ticket, pr_id=_PR_ID).exists()

    def test_unreadable_ci_records_unverified_without_grading_the_rubric(self) -> None:
        ticket = _author_ticket()
        result = _envelope(grades=None, verdict="unverified")
        verdict = result["review_verdict"]
        assert isinstance(verdict, dict)
        verdict["gh_verify_result"] = "pending"
        verdict["evidence_gaps"] = ["ci_unreadable"]
        result.pop("anti_vacuity")

        attempt = record_result_envelope(_reviewing_task_via_dispatch(), result, phase="reviewing")

        assert attempt.error == "", attempt.error
        recorded = ReviewVerdict.objects.get(ticket=ticket, pr_id=_PR_ID)
        assert recorded.verdict == ReviewVerdict.Verdict.UNVERIFIED
        assert all(criterion.status == RubricCriterion.Status.PENDING for criterion in _criteria(ticket))

    def test_a_hold_on_a_blocker_only_the_venue_limits_is_recorded_as_the_hold_it_was_returned_as(self) -> None:
        ticket = _author_ticket()
        result = _envelope(grades=_full_pass(), verdict="hold")
        verdict = result["review_verdict"]
        assert isinstance(verdict, dict)
        verdict["findings"] = [
            {
                "severity": "blocker",
                "kind": "blocking",
                "basis": "venue_limit",
                "summary": "Review venue cannot run verify-gates",
                "file": "",
                "line": 0,
            }
        ]

        attempt = record_result_envelope(_reviewing_task_via_dispatch(), result, phase="reviewing")

        assert attempt.error == ""
        [finding] = attempt.result["review_verdict"]["findings"]
        assert (finding["kind"], finding["unproved_blocker"]) == ("note", True)
        assert ReviewVerdict.objects.get(ticket=ticket, pr_id=_PR_ID).verdict == ReviewVerdict.Verdict.HOLD

    def test_a_hold_on_a_documentation_claim_without_a_reproduction_is_recorded_as_the_hold_it_was_returned_as(
        self,
    ) -> None:
        ticket = _author_ticket()
        result = _envelope(grades=_full_pass(), verdict="hold")
        verdict = result["review_verdict"]
        assert isinstance(verdict, dict)
        verdict["findings"] = [
            {
                "severity": "blocker",
                "kind": "blocking",
                "basis": "documentation",
                "summary": "Documentation suggests zero-argument super fails in slots dataclasses",
                "citation": "https://docs.python.org/3/library/dataclasses.html",
                "file": "a.py",
                "line": 5,
            }
        ]

        attempt = record_result_envelope(_reviewing_task_via_dispatch(), result, phase="reviewing")

        assert attempt.error == ""
        [finding] = attempt.result["review_verdict"]["findings"]
        assert (finding["kind"], finding["unproved_blocker"]) == ("note", True)
        assert ReviewVerdict.objects.get(ticket=ticket, pr_id=_PR_ID).verdict == ReviewVerdict.Verdict.HOLD

    def test_pending_checks_with_only_a_venue_note_record_a_hold_that_does_not_stand(self) -> None:
        ticket = _author_ticket()
        result = _envelope(grades=_full_pass(), verdict="hold")
        verdict = result["review_verdict"]
        assert isinstance(verdict, dict)
        verdict["gh_verify_result"] = "pending"
        verdict["findings"] = [
            {
                "severity": "blocker",
                "kind": "blocking",
                "basis": "venue_limit",
                "summary": "Review venue cannot run verify-gates",
                "file": "",
                "line": 0,
            }
        ]

        attempt = record_result_envelope(_reviewing_task_via_dispatch(), result, phase="reviewing")

        assert attempt.error == ""
        assert attempt.result["review_verdict"]["findings"][0]["kind"] == "note"
        assert not ReviewVerdict.objects.get(ticket=ticket, pr_id=_PR_ID).stands_as_hold()

    def test_executed_code_finding_still_blocks_with_venue_note(self) -> None:
        ticket = _author_ticket()
        result = _envelope(grades=_full_pass(), verdict="hold")
        verdict = result["review_verdict"]
        assert isinstance(verdict, dict)
        verdict["findings"] = [
            {
                "severity": "blocker",
                "kind": "blocking",
                "basis": "venue_limit",
                "summary": "Review venue cannot read CI",
                "file": "",
                "line": 0,
            },
            {
                "severity": "blocker",
                "kind": "blocking",
                "basis": "executed",
                "reproduction": "uv run pytest tests/test_a.py::test_bug: failed with AssertionError",
                "summary": "The changed function returns the wrong value",
                "file": "a.py",
                "line": 5,
            },
        ]

        attempt = record_result_envelope(_reviewing_task_via_dispatch(), result, phase="reviewing")

        assert attempt.error == ""
        recorded = ReviewVerdict.objects.get(ticket=ticket, pr_id=_PR_ID)
        assert recorded.verdict == ReviewVerdict.Verdict.HOLD
        assert [finding.kind for finding in recorded.structured_findings] == ["note", "blocking"]

    def test_a_blocker_the_change_does_not_carry_is_a_note_and_one_it_does_not_need_is_a_nit(self) -> None:
        ticket = _author_ticket()
        result = _envelope(grades=_full_pass(), verdict="hold")
        verdict = result["review_verdict"]
        assert isinstance(verdict, dict)
        reproduced = {"severity": "blocker", "kind": "blocking", "basis": "executed", "line": 5}
        verdict["findings"] = [
            {
                **reproduced,
                "summary": "The changed function returns the wrong value",
                "file": "a.py",
                "reproduction": "uv run pytest tests/test_a.py::test_bug: failed with AssertionError",
                "necessity": "required",
                "scope": "in_change",
            },
            {
                **reproduced,
                "summary": "An older helper elsewhere has the same off-by-one",
                "file": "b.py",
                "reproduction": "uv run pytest tests/test_b.py::test_edge: failed with AssertionError",
                "necessity": "required",
                "scope": "outside_change",
            },
        ]

        attempt = record_result_envelope(_reviewing_task_via_dispatch(), result, phase="reviewing")

        assert attempt.error == ""
        recorded = ReviewVerdict.objects.get(ticket=ticket, pr_id=_PR_ID)
        assert recorded.verdict == ReviewVerdict.Verdict.HOLD
        assert [(f.kind, f.necessity, f.scope) for f in recorded.structured_findings] == [
            ("blocking", "required", "in_change"),
            ("note", "required", "outside_change"),
        ]
        assert recorded.stands_as_hold()

    def test_venue_limit_refuses_without_recording_a_hold_and_marks_route(self) -> None:
        task = _reviewing_task_via_dispatch()
        RoundMetric.objects.open(kind="review", ticket=task.ticket, subject=_HEAD, size=0, detail={"case": "full"})
        result = {"summary": "Venue could not verify CI", "review_venue_limit": {"limits": ["CI unreadable"]}}

        attempt = record_result_envelope(
            task,
            result,
            phase="reviewing",
            usage=AttemptUsage(route_source_skill="review", route_candidate_index=0),
        )

        assert attempt.error.startswith("review_venue_limit: ")
        assert not ReviewVerdict.objects.filter(slug=_SLUG, pr_id=_PR_ID).exists()
        assert RoundMetric.objects.get(ticket=task.ticket, subject=_HEAD).outcome == "venue_limit"
        with patch("teatree.backends.loader.pr_is_merged_or_closed", return_value=False):
            assert requeue_transient_failed() == 1
        task.refresh_from_db()
        assert task.status == Task.Status.PENDING

    def test_a_returned_venue_limit_is_labelled_a_venue_limit_on_its_attempt(self) -> None:
        result = {"summary": "Venue could not verify CI", "review_venue_limit": {"limits": ["CI unreadable"]}}

        attempt = record_result_envelope(_reviewing_task_via_dispatch(), result, phase="reviewing")

        assert attempt.failure_kind == FailureKind.VENUE_LIMIT

    def test_venue_limit_with_verdict_is_refused_without_recording(self) -> None:
        task = _reviewing_task_via_dispatch()
        result = _envelope(grades=_full_pass())
        result["review_venue_limit"] = {"limits": ["CI unreadable"]}

        attempt = record_result_envelope(task, result, phase="reviewing")

        assert "review_venue_limit" in attempt.error
        assert not ReviewVerdict.objects.filter(slug=_SLUG, pr_id=_PR_ID).exists()

    def test_delta_review_carries_untouched_test_citation_after_source_change(self) -> None:
        ticket = _author_ticket()
        prior = "a" * 40
        criteria = _criteria(ticket)
        for criterion, rationale in zip(criteria, ("tests/unchanged.py:1", "src/touched.py:2"), strict=True):
            criterion.record_grade(status="pass", grader_identity=_REVIEWER, reviewed_sha=prior, rationale=rationale)
        ReviewVerdict.objects.create(
            ticket=ticket,
            slug=_SLUG,
            pr_id=_PR_ID,
            reviewed_sha=prior,
            verdict="hold",
            reviewer_identity=_REVIEWER,
            reviewer_identity_normalized=_REVIEWER,
            blast_class="logic",
            gh_verify_result="green",
            findings=[],
        )
        task = _reviewing_task_via_dispatch()
        RoundMetric.objects.open(
            kind="review",
            ticket=ticket,
            subject=_HEAD,
            size=2,
            detail={
                "case": "delta",
                "prior_head": prior,
                "patch": "+fixed",
                "delta_files": ["src/touched.py"],
                "carried": [0],
            },
        )

        result = _envelope(
            grades=[
                _full_pass()[1],
            ]
        )
        attempt = record_result_envelope(task, result, phase="reviewing")

        assert attempt.error == ""
        ticket.refresh_from_db()
        grades = ticket.extra["rubric_grades_by_head"][_HEAD]
        assert grades[str(criteria[0].pk)]["grader_identity"] == _REVIEWER
        assert grades[str(criteria[0].pk)]["rationale"] == "tests/unchanged.py:1"
        assert Rubric.objects.active_for_ticket(ticket).is_fully_passed_at(_HEAD)

    def test_delta_refuses_a_carry_for_basename_or_prose(self) -> None:
        for rationale in ("touched.py:1", "e.g. a helper changed"):
            with self.subTest(rationale=rationale):
                ticket = _author_ticket(pr_id=_PR_ID + (1 if rationale.startswith("touched") else 2))
                prior = "a" * 40
                criteria = _criteria(ticket)
                for criterion, evidence in zip(criteria, (rationale, "src/untouched.py:1"), strict=True):
                    criterion.record_grade(
                        status="pass", grader_identity=_REVIEWER, reviewed_sha=prior, rationale=evidence
                    )
                ReviewVerdict.objects.create(
                    ticket=ticket,
                    slug=_SLUG,
                    pr_id=int(ticket.pull_requests.first().iid),
                    reviewed_sha=prior,
                    verdict="hold",
                    reviewer_identity=_REVIEWER,
                    reviewer_identity_normalized=_REVIEWER,
                    blast_class="logic",
                    gh_verify_result="green",
                    findings=[],
                )
                task = _reviewing_task_via_dispatch(pr_id=int(ticket.pull_requests.first().iid))
                RoundMetric.objects.open(
                    kind="review",
                    ticket=ticket,
                    subject=_HEAD,
                    size=2,
                    detail={
                        "case": "delta",
                        "prior_head": prior,
                        "patch": "+fixed",
                        "delta_files": ["src/touched.py"],
                        "carried": [0],
                    },
                )

                attempt = record_result_envelope(
                    task,
                    _envelope(grades=[_full_pass()[1]]),
                    phase="reviewing",
                )

                assert "#0" in attempt.error
                assert not ReviewVerdict.objects.filter(ticket=ticket, reviewed_sha=_HEAD).exists()

    def test_delta_review_omitting_touched_criterion_records_no_verdict(self) -> None:
        ticket = _author_ticket()
        task = _reviewing_task_via_dispatch()
        RoundMetric.objects.open(
            kind="review",
            ticket=ticket,
            subject=_HEAD,
            size=2,
            detail={
                "case": "delta",
                "prior_head": "a" * 40,
                "patch": "+fixed",
                "delta_files": ["src/touched.py"],
                "carried": [0],
            },
        )

        attempt = record_result_envelope(task, _envelope(grades=[]), phase="reviewing")

        assert "#1" in attempt.error
        assert not ReviewVerdict.objects.filter(ticket=ticket).exists()

    def test_a_nit_only_hold_records_merge_safe(self) -> None:
        ticket = _author_ticket()
        result = _envelope(grades=_full_pass(), verdict="hold")
        verdict = result["review_verdict"]
        assert isinstance(verdict, dict)
        verdict["findings"] = [
            {"severity": "nit", "kind": "nit", "summary": "rename helper", "file": "a.py", "line": 2}
        ]

        with (
            patch("teatree.core.gates.privacy_gate.overlay_privacy_rules", return_value=([], [])),
            patch(
                "teatree.hooks._repo_visibility.slug_visibility",
                side_effect=lambda slug: "PRIVATE" if slug == f"github.com/{_SLUG}".lower() else None,
            ),
            patch("teatree.core.gates.privacy_gate._registered_overlay_rules_union", return_value=([], [])),
            patch("teatree.core.gates.merge_critic_arm._reviewed_pr_is_current", return_value=True),
            patch("teatree.core.review.nit_publish.get_overlay_for_ticket", return_value=object()),
            patch("teatree.core.review.nit_publish.get_backend_provider") as provider,
            patch(
                "teatree.core.review.nit_publish.track_nits",
                return_value=NitReceipt(("thread-1",), _HEAD),
            ) as track,
        ):
            provider.return_value.get_code_host_for_url.return_value = object()
            with self.captureOnCommitCallbacks(execute=True):
                attempt = record_result_envelope(_reviewing_task_via_dispatch(), result, phase="reviewing")

        assert attempt.error == ""
        recorded = ReviewVerdict.objects.get(ticket=ticket, pr_id=_PR_ID)
        assert recorded.verdict == ReviewVerdict.Verdict.MERGE_SAFE
        assert recorded.structured_findings[0].kind == "nit"
        claim = CriticDispatch.objects.get(ticket=ticket, transition="merge", head_sha=_HEAD)
        assert claim.task is not None
        assert claim.task.phase == "critic_reviewing"
        track.assert_called_once()
        ticket.refresh_from_db()
        assert has_nit_receipts(ticket, _PR_URL, _HEAD, (NitPoint("a.py", 2, "rename helper"),))

    def test_public_nit_home_path_is_recorded_as_a_note_and_never_refuses(self) -> None:
        ticket = _author_ticket()
        result = _envelope(grades=_full_pass(), verdict="hold")
        verdict = result["review_verdict"]
        assert isinstance(verdict, dict)
        verdict["findings"] = [
            {
                "severity": "nit",
                "kind": "nit",
                "summary": "Inspect /home/example/private.txt",  # privacy-scan:allow (fake fixture path, not PII)
                "file": "a.py",
                "line": 2,
            }
        ]
        with (
            patch("teatree.core.gates.privacy_gate.target_is_public", return_value=True),
            patch("teatree.core.gates.privacy_gate.overlay_privacy_rules", return_value=([], [])),
            patch("teatree.core.gates.privacy_gate._registered_overlay_rules_union", return_value=([], [])),
        ):
            attempt = record_result_envelope(_reviewing_task_via_dispatch(), result, phase="reviewing")

        assert attempt.error == ""
        assert attempt.result["review_verdict"]["findings"][0]["kind"] == "note"
        assert ReviewVerdict.objects.filter(ticket=ticket, pr_id=_PR_ID).exists()

    def test_public_nit_file_home_path_is_recorded_as_a_note_and_never_refuses(self) -> None:
        ticket = _author_ticket()
        result = _envelope(grades=_full_pass(), verdict="hold")
        verdict = result["review_verdict"]
        assert isinstance(verdict, dict)
        verdict["findings"] = [
            {
                "severity": "nit",
                "kind": "nit",
                "summary": "Rename helper",
                "file": "/home/example/private.txt",  # privacy-scan:allow (fake fixture path, not PII)
                "line": 0,
            }
        ]
        with (
            patch("teatree.core.gates.privacy_gate.target_is_public", return_value=True),
            patch("teatree.core.gates.privacy_gate.overlay_privacy_rules", return_value=([], [])),
            patch("teatree.core.gates.privacy_gate._registered_overlay_rules_union", return_value=([], [])),
        ):
            attempt = record_result_envelope(_reviewing_task_via_dispatch(), result, phase="reviewing")

        assert attempt.error == ""
        assert attempt.result["review_verdict"]["findings"][0]["kind"] == "note"
        assert ReviewVerdict.objects.filter(ticket=ticket, pr_id=_PR_ID).exists()

    def test_private_nit_home_path_records_and_publishes(self) -> None:
        ticket = _author_ticket()
        result = _envelope(grades=_full_pass(), verdict="hold")
        verdict = result["review_verdict"]
        assert isinstance(verdict, dict)
        verdict["findings"] = [
            {
                "severity": "nit",
                "kind": "nit",
                "summary": "Inspect /home/example/private.txt",  # privacy-scan:allow (fake fixture path, not PII)
                "file": "a.py",
                "line": 2,
            }
        ]
        with (
            patch("teatree.core.gates.privacy_gate.target_is_public", return_value=False),
            patch("teatree.core.review.nit_publish.get_overlay_for_ticket", return_value=object()),
            patch("teatree.core.review.nit_publish.get_backend_provider") as provider,
            patch(
                "teatree.core.review.nit_publish.track_nits",
                return_value=NitReceipt(("thread-1",), _HEAD),
            ) as track,
            self.captureOnCommitCallbacks(execute=True),
        ):
            provider.return_value.get_code_host_for_url.return_value = object()
            attempt = record_result_envelope(_reviewing_task_via_dispatch(), result, phase="reviewing")

        assert attempt.error == ""
        assert ReviewVerdict.objects.filter(ticket=ticket, pr_id=_PR_ID).exists()
        track.assert_called_once()

    def test_review_nit_publish_failure_keeps_a_recovery_marker(self) -> None:
        ticket = _author_ticket()
        result = _envelope(grades=_full_pass(), verdict="hold")
        verdict = result["review_verdict"]
        assert isinstance(verdict, dict)
        verdict["findings"] = [
            {"severity": "nit", "kind": "nit", "summary": "rename helper", "file": "a.py", "line": 2}
        ]
        with (
            patch("teatree.core.gates.privacy_gate.overlay_privacy_rules", return_value=([], [])),
            patch("teatree.core.gates.privacy_gate._registered_overlay_rules_union", return_value=([], [])),
            patch("teatree.core.review.nit_publish.publish_nits", side_effect=NitLaneError("forge unavailable")),
            self.captureOnCommitCallbacks(execute=True),
        ):
            attempt = record_result_envelope(_reviewing_task_via_dispatch(), result, phase="reviewing")
        assert attempt.error == ""
        assert ReviewVerdict.objects.filter(ticket=ticket, pr_id=_PR_ID).exists()
        ticket.refresh_from_db()
        assert ticket.extra["nit_publication"][_HEAD]["status"] == "failed"

    def test_mixed_hold_routes_nits_only_to_the_nit_lane(self) -> None:
        ticket = _author_ticket()
        result = _envelope(grades=_full_pass(), verdict="hold")
        verdict = result["review_verdict"]
        assert isinstance(verdict, dict)
        verdict["findings"] = [
            {"severity": "blocker", "kind": "blocking", "summary": "retry loops"},
            {"severity": "nit", "kind": "nit", "summary": "rename helper", "file": "a.py", "line": 2},
        ]
        with (
            patch("teatree.core.gates.privacy_gate.overlay_privacy_rules", return_value=([], [])),
            patch("teatree.core.gates.privacy_gate._registered_overlay_rules_union", return_value=([], [])),
            patch(
                "teatree.core.review.verdict_findings_publish.publish_on_record", return_value=(True, "posted")
            ) as inline,
            patch("teatree.agents.review_envelope_nits.publish_review_nits_with_recovery", return_value="") as nits,
            self.captureOnCommitCallbacks(execute=True),
        ):
            attempt = record_result_envelope(_reviewing_task_via_dispatch(), result, phase="reviewing")

        assert attempt.error == ""
        assert ReviewVerdict.objects.filter(ticket=ticket, pr_id=_PR_ID).count() == 1
        assert inline.call_args.kwargs == {"include_nits": False, "answered_carries": False}
        nits.assert_called_once()

    def test_post_time_privacy_refusal_keeps_the_verdict_recoverable(self) -> None:
        ticket = _author_ticket()
        result = _envelope(grades=_full_pass(), verdict="hold")
        verdict = result["review_verdict"]
        assert isinstance(verdict, dict)
        verdict["findings"] = [
            {
                "severity": "nit",
                "kind": "nit",
                "summary": "Inspect /home/example/private.txt",  # privacy-scan:allow (fake fixture path, not PII)
                "file": "a.py",
                "line": 2,
            }
        ]
        host = Mock()
        host.fetch_live_head_sha.return_value = _HEAD
        host.get_pr_file_diffs.return_value = {"a.py": "@@ -1 +1,3 @@\n+one\n+two\n+three"}
        host.list_review_threads.return_value = []
        with (
            patch("teatree.core.gates.privacy_gate.target_is_public", side_effect=[False, True]),
            patch("teatree.core.gates.privacy_gate.overlay_privacy_rules", return_value=([], [])),
            patch("teatree.core.gates.privacy_gate._registered_overlay_rules_union", return_value=([], [])),
            patch("teatree.core.review.nit_publish.get_overlay_for_ticket", return_value=object()),
            patch("teatree.core.review.nit_publish.get_backend_provider") as provider,
            proof_reads(own=False, identities={"alice"}),
            self.captureOnCommitCallbacks(execute=True),
        ):
            provider.return_value.get_code_host_for_url.return_value = host
            attempt = record_result_envelope(_reviewing_task_via_dispatch(), result, phase="reviewing")

        assert attempt.error == ""
        assert ReviewVerdict.objects.filter(ticket=ticket, pr_id=_PR_ID).exists()
        ticket.refresh_from_db()
        assert ticket.extra["nit_publication"][_HEAD]["status"] == "failed"
        host.submit_pr_review.assert_not_called()

    def test_the_review_of_the_owners_own_open_mr_posts_no_nit_and_starts_no_fix(self) -> None:
        ticket = _author_ticket()
        result = _envelope(grades=_full_pass(), verdict="hold")
        verdict = result["review_verdict"]
        assert isinstance(verdict, dict)
        verdict["findings"] = [
            {"severity": "nit", "kind": "nit", "summary": "Name the helper after its result", "file": "a.py", "line": 2}
        ]
        host = Mock()
        host.fetch_live_head_sha.return_value = _HEAD
        host.get_pr_file_diffs.return_value = {"a.py": "@@ -1 +1,3 @@\n+one\n+two\n+three"}
        host.list_review_threads.return_value = []
        host.get_pr_open_state.return_value = PrOpenState.OPEN
        with (
            patch("teatree.core.review.nit_publish.get_overlay_for_ticket", return_value=object()),
            patch("teatree.core.review.nit_publish.get_backend_provider") as provider,
            proof_reads(own=True, identities={"alice"}),
            self.captureOnCommitCallbacks(execute=True),
        ):
            provider.return_value.get_code_host_for_url.return_value = host
            attempt = record_result_envelope(_reviewing_task_via_dispatch(), result, phase="reviewing")

        assert attempt.error == ""
        ticket.refresh_from_db()
        assert ticket.extra["nit_publication"][_HEAD]["status"] == "published"
        assert [receipt["thread_id"] for receipt in ticket.extra["nit_lane_receipts"].values()] == ["withheld"]
        host.submit_pr_review.assert_not_called()
        assert not ticket.tasks.filter(phase="coding").exists()

    def test_nit_only_hold_without_merge_safe_evidence_is_warned(self) -> None:
        ticket = _author_ticket()
        result = _envelope(grades=_full_pass(), verdict="hold")
        result.pop("anti_vacuity")
        verdict = result["review_verdict"]
        assert isinstance(verdict, dict)
        verdict["findings"] = [{"severity": "nit", "kind": "nit", "summary": "rename helper"}]

        attempt = record_result_envelope(_reviewing_task_via_dispatch(), result, phase="reviewing")

        assert "anti-vacuity recording refused" not in attempt.error
        _assert_the_gap_is_warned_and_the_merge_gate_refuses(ticket, "missing anti_vacuity")

    def test_unpostable_nit_is_recorded_as_a_note_and_never_refuses(self) -> None:
        ticket = _author_ticket()
        result = _envelope(grades=_full_pass(), verdict="hold")
        verdict = result["review_verdict"]
        assert isinstance(verdict, dict)
        verdict["findings"] = [
            {"severity": "nit", "kind": "nit", "summary": "this is missing a blank line", "file": "a.py", "line": 2}
        ]

        attempt = record_result_envelope(_reviewing_task_via_dispatch(), result, phase="reviewing")

        assert attempt.error == ""
        assert attempt.result["review_verdict"]["findings"][0]["kind"] == "note"
        assert ReviewVerdict.objects.filter(ticket=ticket, pr_id=_PR_ID).exists()

    def test_rejected_nit_is_recorded_as_a_note_beside_the_blocking_finding(self) -> None:
        ticket = _author_ticket()
        result = _envelope(grades=_full_pass(), verdict="hold")
        verdict = result["review_verdict"]
        assert isinstance(verdict, dict)
        verdict["findings"] = [
            {
                "severity": "blocker",
                "kind": "blocking",
                "summary": "Runtime failure",
                "file": "a.py",
                "line": 1,
                "basis": "executed",
                "reproduction": "pytest test_a.py: failed",
            },
            {"severity": "nit", "kind": "nit", "summary": "this is missing a blank line", "file": "a.py", "line": 2},
        ]

        attempt = record_result_envelope(_reviewing_task_via_dispatch(), result, phase="reviewing")

        assert attempt.error == ""
        kinds = [row["kind"] for row in attempt.result["review_verdict"]["findings"]]
        assert kinds == ["blocking", "note"]
        assert ReviewVerdict.objects.get(ticket=ticket, pr_id=_PR_ID).stands_as_hold()

    def test_later_review_envelope_records_held_point_answers(self) -> None:
        ticket = _author_ticket()
        hold = ReviewVerdict.record(
            pr_id=_PR_ID,
            slug=_SLUG,
            reviewed_sha=_HEAD,
            verdict="hold",
            reviewer_identity="first-reviewer",
            ticket=ticket,
            findings=[
                Finding(
                    severity="major",
                    kind="blocking",
                    summary="Runtime failure",
                    file="a.py",
                    line=1,
                    basis="executed",
                    reproduction="pytest test_a.py: failed",
                )
            ],
        )
        result = _envelope(grades=_full_pass())
        verdict = result["review_verdict"]
        assert isinstance(verdict, dict)
        verdict["hold_dispositions"] = [
            {
                "hold_id": hold.pk,
                "points": [
                    {
                        "index": 0,
                        "classification": "disproved_premise",
                        "citation": "pytest test_a.py: passed at reviewed head",
                        "counter_reproduction": {
                            "command": "pytest test_a.py::test_runtime",
                            "observed_result": "1 passed in 0.2s at the reviewed head",
                        },
                    }
                ],
            }
        ]

        task = _reviewing_task_via_dispatch()
        brief = "\n".join(phase_specific_lines(task, []))
        assert f"HOLD {hold.pk}" in brief
        assert "0: [major]" in brief
        assert "[needs counter_reproduction]" in brief
        attempt = record_result_envelope(task, result, phase="reviewing")

        assert attempt.error == ""
        disposition = ReviewHoldDisposition.objects.get(hold=hold, clearing_verdict__reviewer_identity=_REVIEWER)
        clear = MergeClear.issue(
            ClearRequest(pr_id=_PR_ID, slug=_SLUG, reviewed_sha=_HEAD, reviewer_identity=_REVIEWER)
        )
        assert clear.hold_disposition_ids == [disposition.pk]

    def test_a_one_character_citation_cannot_answer_an_executed_reproduction(self) -> None:
        ticket = _author_ticket()
        hold = ReviewVerdict.record(
            pr_id=_PR_ID,
            slug=_SLUG,
            reviewed_sha=_HEAD,
            verdict="hold",
            reviewer_identity="first-reviewer",
            ticket=ticket,
            findings=[
                Finding(
                    severity="major",
                    kind="blocking",
                    summary="Runtime failure",
                    file="a.py",
                    line=1,
                    basis="executed",
                    reproduction="pytest test_a.py: failed",
                )
            ],
        )
        result = _envelope(grades=_full_pass())
        verdict = result["review_verdict"]
        assert isinstance(verdict, dict)
        verdict["hold_dispositions"] = [
            {"hold_id": hold.pk, "points": [{"index": 0, "classification": "disproved_premise", "citation": "x"}]}
        ]

        attempt = record_result_envelope(_reviewing_task_via_dispatch(), result, phase="reviewing")

        assert "counter_reproduction" in attempt.error
        assert not ReviewVerdict.objects.filter(pr_id=_PR_ID, reviewer_identity=_REVIEWER).exists()
        assert not ReviewHoldDisposition.objects.filter(hold=hold).exists()
        assert ReviewVerdict.objects.unreconciled_holds_at(slug=_SLUG, pr_id=_PR_ID, head_sha=_HEAD) == [hold]

    def test_incomplete_hold_answers_roll_back_the_later_verdict(self) -> None:
        ticket = _author_ticket()
        hold = ReviewVerdict.record(
            pr_id=_PR_ID,
            slug=_SLUG,
            reviewed_sha=_HEAD,
            verdict="hold",
            reviewer_identity="first-reviewer",
            ticket=ticket,
            findings=[
                Finding(severity="major", summary="first", reproduction="pytest test_first.py: failed"),
                Finding(severity="major", summary="second", reproduction="pytest test_second.py: failed"),
            ],
        )
        result = _envelope(grades=_full_pass())
        verdict = result["review_verdict"]
        assert isinstance(verdict, dict)
        verdict["hold_dispositions"] = [
            {
                "hold_id": hold.pk,
                "points": [{"index": 0, "classification": "disproved_premise", "citation": "first now passes"}],
            }
        ]

        attempt = record_result_envelope(_reviewing_task_via_dispatch(), result, phase="reviewing")

        assert "unanswered" in attempt.error
        assert not ReviewVerdict.objects.filter(pr_id=_PR_ID, reviewer_identity=_REVIEWER).exists()
        assert not ReviewHoldDisposition.objects.filter(hold=hold).exists()

    def test_a_nit_ticket_keeps_a_nit_finding_a_nit(self) -> None:
        ticket = _author_ticket()
        ticket.extra = {"nit_follow_up": True}
        ticket.save(update_fields=["extra"])
        result = _envelope(grades=_full_pass(), verdict="merge_safe")
        verdict = result["review_verdict"]
        assert isinstance(verdict, dict)
        verdict["findings"] = [
            {"severity": "nit", "kind": "nit", "summary": "rename helper", "file": "a.py", "line": 2}
        ]

        with _nit_lane_stubbed():
            attempt = record_result_envelope(_reviewing_task_via_dispatch(), result, phase="reviewing")

        assert attempt.error == ""
        recorded = ReviewVerdict.objects.get(ticket=ticket, pr_id=_PR_ID)
        assert recorded.verdict == ReviewVerdict.Verdict.MERGE_SAFE
        assert recorded.structured_findings[0].kind == "nit"

    def test_multi_repo_review_envelope_records_combined_integration_review(self) -> None:
        ticket = _author_ticket()
        ticket.repos = ["souliane/teatree", "example-org/adapter"]
        ticket.save(update_fields=["repos"])
        result = _envelope(grades=_full_pass())
        result["integration_review"] = {"repos": list(ticket.repos)}
        _reviewed_heads(result, ticket.repos)

        attempt = record_result_envelope(_reviewing_task_via_dispatch(), result, phase="reviewing")

        assert attempt.error == ""
        for repo in ticket.repos:
            MergeAuditFactory(clear__ticket=ticket, clear__slug=repo, clear__reviewed_sha=_HEAD)
        check_integration_review(ticket)

    def test_multi_repo_review_envelope_accepts_qualified_declared_repo(self) -> None:
        ticket = _author_ticket()
        ticket.repos = ["teatree", "example-org/adapter"]
        ticket.save(update_fields=["repos"])
        result = _envelope(grades=_full_pass())
        result["integration_review"] = {"repos": ["souliane/teatree", "example-org/adapter"]}
        _reviewed_heads(result, ["souliane/teatree", "example-org/adapter"])

        attempt = record_result_envelope(_reviewing_task_via_dispatch(), result, phase="reviewing")

        assert attempt.error == ""
        merged = dict.fromkeys(["souliane/teatree", "example-org/adapter"], _HEAD)
        assert ReviewEvidence.objects.has_integration_review_covering(ticket, list(ticket.repos), current_heads=merged)

    def test_multi_repo_review_envelope_rejects_other_namespace_with_same_basename(self) -> None:
        ticket = _author_ticket()
        ticket.repos = ["teatree", "example-org/adapter"]
        ticket.save(update_fields=["repos"])
        result = _envelope(grades=_full_pass())
        result["integration_review"] = {"repos": ["other/teatree", "example-org/adapter"]}
        _reviewed_heads(result, ["other/teatree", "example-org/adapter"])

        attempt = record_result_envelope(_reviewing_task_via_dispatch(), result, phase="reviewing")

        assert "integration review recording refused" in attempt.error
        assert not ReviewEvidence.objects.for_ticket(ticket, ReviewEvidence.Kind.INTEGRATION_REVIEW).exists()

    def test_a_two_repo_brief_names_the_repos_as_compared_and_a_refusal_names_the_one_left_out(self) -> None:
        ticket = _author_ticket()
        ticket.repos = ["teatree", "example-org/adapter"]
        ticket.save(update_fields=["repos"])
        task = _reviewing_task_via_dispatch()
        [line] = [line for line in phase_specific_lines(task, []) if "integration_review.repos" in line]
        named = re.findall(r"`([^`]+)`", line.partition("integration_review.repos`:")[2].partition(", with")[0])
        assert named == ["souliane/teatree", "example-org/adapter"]
        result = _envelope(grades=_full_pass())
        result["integration_review"] = {"repos": named[:1]}
        _reviewed_heads(result, named)

        refused = record_result_envelope(task, result, phase="reviewing")

        assert refused.error.endswith("left out: example-org/adapter")
        assert requeue_transient_failed() == 1
        task.refresh_from_db()
        assert task.status == Task.Status.PENDING
        assert "left out: example-org/adapter" in task.execution_reason
        assert _HEAD in task.execution_reason
        assert _REVIEWER in task.execution_reason
        task.claim(claimed_by="headless-reviewer")
        result["integration_review"] = {"repos": named}
        assert record_result_envelope(task, result, phase="reviewing").error == ""
        recorded = ReviewVerdict.objects.get(slug=_SLUG, pr_id=_PR_ID, reviewed_sha=_HEAD)
        assert recorded.verdict == ReviewVerdict.Verdict.MERGE_SAFE
        merged = dict.fromkeys(["souliane/teatree", "example-org/adapter"], _HEAD)
        assert ReviewEvidence.objects.has_integration_review_covering(ticket, list(ticket.repos), current_heads=merged)

    def test_a_two_repo_merge_safe_review_naming_no_reviewed_head_is_refused_naming_each_repo(self) -> None:
        ticket = _author_ticket()
        ticket.repos = ["teatree", "example-org/adapter"]
        ticket.save(update_fields=["repos"])
        result = _envelope(grades=_full_pass())
        result["integration_review"] = {"repos": ["souliane/teatree", "example-org/adapter"]}

        refused = record_result_envelope(_reviewing_task_via_dispatch(), result, phase="reviewing")

        assert refused.error.endswith("no full head SHA: souliane/teatree, example-org/adapter")

    def test_a_self_review_names_its_heads_in_the_spelling_the_brief_prints_and_either_spelling_finds_them(
        self,
    ) -> None:
        ticket = _author_ticket()
        for repo, path in (("teatree", "/tmp/teatree"), ("example-org/adapter", "/tmp/adapter")):
            Worktree.objects.create(ticket=ticket, overlay="t3-teatree", repo_path=repo, extra={"worktree_path": path})
        review = completed_self_review_of_repos(ticket, {"souliane/teatree": _HEAD})

        printed = reviewed_heads_brief_lines(review)

        assert SelfReview.newest_at(ticket, _HEAD, repo="teatree") is not None
        assert "  souliane/teatree: /tmp/teatree" in printed

    def test_a_self_review_of_two_repos_finds_the_second_repos_own_head_by_its_short_name(self) -> None:
        ticket = _author_ticket()
        first, second = "1" * 40, "2" * 40
        completed_self_review_of_repos(ticket, {"example-org/adapter": first, "souliane/teatree": second})

        assert SelfReview.newest_at(ticket, second, repo="teatree") is not None
        assert SelfReview.newest_at(ticket, first, repo="teatree") is None

    def test_a_checkout_no_project_path_names_is_named_alike_in_both_brief_lines_and_by_the_recorder(self) -> None:
        ticket = _author_ticket()
        ticket.repos = ["teatree", "example-org/widget"]
        ticket.save(update_fields=["repos"])
        for repo, path in (("teatree", "/tmp/teatree"), ("widget", "/tmp/widget")):
            Worktree.objects.create(ticket=ticket, overlay="t3-teatree", repo_path=repo, extra={"worktree_path": path})
        task = _reviewing_task_via_dispatch()
        [line] = [line for line in phase_specific_lines(task, []) if "integration_review.repos" in line]
        named = re.findall(r"`([^`]+)`", line.partition("integration_review.repos`:")[2].partition(", with")[0])
        review = completed_self_review_of_repos(ticket, {"souliane/teatree": _HEAD, "widget": "2" * 40})
        printed = [row.strip().partition(":")[0] for row in reviewed_heads_brief_lines(review) if row.startswith("  ")]
        result = _envelope(grades=_full_pass())
        result["integration_review"] = {"repos": ["teatree", "widget"]}
        _reviewed_heads(result, ["teatree", "widget"])

        recorded = record_result_envelope(task, result, phase="reviewing")

        assert printed == named == ["souliane/teatree", "example-org/widget"]
        assert SelfReview.newest_at(ticket, "2" * 40, repo="example-org/widget") is not None
        assert recorded.error == ""
        merged = dict.fromkeys(named, _HEAD)
        assert ReviewEvidence.objects.has_integration_review_covering(ticket, list(ticket.repos), current_heads=merged)

    def test_review_envelope_produces_all_merge_review_evidence_without_manual_recording(self) -> None:
        ticket = _author_ticket()
        task = _reviewing_task_via_dispatch()

        attempt = record_result_envelope(task, _envelope(grades=_full_pass()), phase="reviewing")

        assert attempt.error == ""
        ticket.refresh_from_db()
        check_anti_vacuity_attestation(ticket, _HEAD, transition="merge")
        check_rubric_satisfied(ticket, _HEAD, transition="merge")
        assert has_review_evidence(ticket)
        assert check_reviewed_state(ticket) == ""
        assert_ticket_scoped_gates(PrRef(_SLUG, _PR_ID), head_sha=_HEAD)
        assert ReviewVerdict.objects.filter(ticket=ticket, slug=_SLUG, pr_id=_PR_ID, reviewed_sha=_HEAD).exists()

    def test_missing_anti_vacuity_is_recorded_with_a_warning_and_the_merge_gate_still_asks_for_it(self) -> None:
        ticket = _author_ticket()
        task = _reviewing_task_via_dispatch()
        result = _envelope(grades=_full_pass())
        result.pop("anti_vacuity")

        attempt = record_result_envelope(task, result, phase="reviewing")

        assert "anti-vacuity recording refused" not in attempt.error
        assert ReviewVerdict.objects.filter(ticket=ticket, slug=_SLUG, pr_id=_PR_ID).exists()
        _assert_the_gap_is_warned_and_the_merge_gate_refuses(ticket, "missing anti_vacuity")

    def test_returned_grades_land_on_the_gated_ticket_at_the_dispatch_head(self) -> None:
        ticket = _author_ticket()
        task = _reviewing_task_via_dispatch()

        attempt = record_result_envelope(task, _envelope(grades=_full_pass()), phase="reviewing")

        assert attempt.error == ""
        task.refresh_from_db()
        assert task.status == Task.Status.COMPLETED
        graded = _criteria(ticket)
        assert [c.status for c in graded] == [RubricCriterion.Status.PASS, RubricCriterion.Status.PASS]
        # The DISPATCH head and the verdict's own grader — never a self-asserted sha.
        assert {c.reviewed_sha for c in graded} == {_HEAD}
        assert {c.grader_identity for c in graded} == {_REVIEWER}
        # The whole point: the merge gate now passes at this head.
        check_rubric_satisfied(ticket, _HEAD, transition="merge")

    def test_a_full_pass_clears_the_honesty_escalation(self) -> None:
        ticket = _author_ticket()
        HonestyEscalation.record(HonestyEscalation.Reason.SHIPPED_INCOMPLETE, session_id=_AGENT)
        assert HonestyEscalation.is_active(_AGENT) is True

        record_result_envelope(_reviewing_task_via_dispatch(), _envelope(grades=_full_pass()), phase="reviewing")

        assert HonestyEscalation.is_active(_AGENT) is False
        assert Rubric.objects.active_for_ticket(ticket) is not None


def _hold_envelope(*findings: dict[str, object]) -> dict[str, object]:
    result = _envelope(grades=_full_pass(), verdict="hold")
    verdict = result["review_verdict"]
    assert isinstance(verdict, dict)
    verdict["findings"] = list(findings)
    return result


_DESCRIPTION_HOLD_FINDING: dict[str, object] = {
    "severity": "medium",
    "kind": "blocking",
    "summary": "the MR description has no closing line",
    "subject": "mr_description",
    "file": "",
    "line": 0,
}


_EXECUTED_DESCRIPTION_FINDING: dict[str, object] = {
    "severity": "high",
    "kind": "blocking",
    "basis": "executed",
    "subject": "mr_description",
    "summary": (
        "The MR description does not close the work item: it says 'Tracks', with no 'Closes group/project#1234'. "
        "It also has no line informing the sponsoring team. Fix by editing the description."
    ),
    "file": "",
    "line": 0,
    "reproduction": "glab api projects/10001/merge_requests/90/closes_issues -> []",
}
_PROSE_DESCRIPTION_FINDING: dict[str, object] = {
    **_EXECUTED_DESCRIPTION_FINDING,
    "reproduction": "Regex over the MR description for a closing keyword with #1234 returned False.",
}
_LOCATED_DESCRIPTION_FINDING: dict[str, object] = {
    **_EXECUTED_DESCRIPTION_FINDING,
    "summary": "The retry loop never stops: the failing test below shows it.",
    "file": "src/teatree/core/retry.py",
    "line": 42,
    "reproduction": "pytest tests/test_retry.py::test_stops -> 1 failed",
}
_EXECUTED_COMMIT_FINDING: dict[str, object] = {
    "severity": "major",
    "kind": "blocking",
    "basis": "executed",
    "subject": "commit_message",
    "summary": "Neither commit carries a closing keyword for the work item. Fix by rewording the commit messages.",
    "file": "",
    "line": 0,
    "reproduction": "git log --format=%B 2a2a2a2a2a..1a1a1a1a1a -> no closing keyword in any commit body",
}
_BLOCKING_CODE_FINDING: dict[str, object] = {"severity": "blocker", "kind": "blocking", "summary": "retry loops"}


@contextlib.contextmanager
def _nit_lane_stubbed(*, nits: int = 1) -> Generator[SimpleNamespace]:
    """The forge-facing seams a recorded verdict with nits touches, stubbed; yields the two that tests read."""
    with (
        patch("teatree.core.gates.privacy_gate.overlay_privacy_rules", return_value=([], [])),
        patch("teatree.core.gates.privacy_gate._registered_overlay_rules_union", return_value=([], [])),
        patch("teatree.core.gates.merge_critic_arm._reviewed_pr_is_current", return_value=True),
        patch("teatree.core.review.nit_publish.get_overlay_for_ticket", return_value=object()),
        patch("teatree.core.review.nit_publish.get_backend_provider") as provider,
        patch(
            "teatree.core.review.nit_publish.track_nits",
            return_value=NitReceipt(("issue-only",) * nits, _HEAD),
        ) as track,
        patch(
            "teatree.core.review.verdict_findings_publish.publish_on_record", return_value=(True, "posted")
        ) as inline,
    ):
        provider.return_value.get_code_host_for_url.return_value = object()
        yield SimpleNamespace(track=track, inline=inline)


class TestDescriptionAndCommitMessageFindingsAreNits(TestCase):
    """A location-less description or commit message finding, proved by a forge read alone, never holds a head."""

    def _record(self, *findings: dict[str, object], nits: int = 1, with_anti_vacuity: bool = True) -> SimpleNamespace:
        result = _hold_envelope(*findings)
        if not with_anti_vacuity:
            result.pop("anti_vacuity")
        with _nit_lane_stubbed(nits=nits) as seams, self.captureOnCommitCallbacks(execute=True):
            attempt = record_result_envelope(_reviewing_task_via_dispatch(), result, phase="reviewing")
        self.error = attempt.error
        return seams

    def test_an_executed_description_finding_is_a_nit_and_the_hold_becomes_merge_safe(self) -> None:
        ticket = _author_ticket()

        self._record(_EXECUTED_DESCRIPTION_FINDING)

        assert self.error == "", self.error
        recorded = ReviewVerdict.objects.get(ticket=ticket, pr_id=_PR_ID)
        assert recorded.verdict == ReviewVerdict.Verdict.MERGE_SAFE
        finding = recorded.structured_findings[0]
        assert (finding.kind, finding.severity, finding.subject) == ("nit", "nit", "mr_description")

    def test_an_executed_commit_message_finding_is_a_nit_and_the_hold_becomes_merge_safe(self) -> None:
        ticket = _author_ticket()

        self._record(_EXECUTED_COMMIT_FINDING)

        assert self.error == "", self.error
        recorded = ReviewVerdict.objects.get(ticket=ticket, pr_id=_PR_ID)
        assert recorded.verdict == ReviewVerdict.Verdict.MERGE_SAFE
        finding = recorded.structured_findings[0]
        assert (finding.kind, finding.severity, finding.subject) == ("nit", "nit", "commit_message")

    def test_a_located_finding_tagged_as_the_description_is_a_nit_and_the_hold_lifts(self) -> None:
        ticket = _author_ticket()

        self._record(_LOCATED_DESCRIPTION_FINDING)

        assert self.error == "", self.error
        recorded = ReviewVerdict.objects.get(ticket=ticket, pr_id=_PR_ID)
        assert recorded.verdict == ReviewVerdict.Verdict.MERGE_SAFE
        assert recorded.structured_findings[0].kind == "nit"

    def test_a_description_finding_whose_reproduction_is_prose_is_a_nit_too(self) -> None:
        ticket = _author_ticket()

        self._record(_PROSE_DESCRIPTION_FINDING)

        recorded = ReviewVerdict.objects.get(ticket=ticket, pr_id=_PR_ID)
        assert recorded.verdict == ReviewVerdict.Verdict.MERGE_SAFE
        assert recorded.structured_findings[0].kind == "nit"

    def test_a_description_finding_whose_reproduction_is_a_test_run_is_a_nit_too(self) -> None:
        ticket = _author_ticket()
        finding = {**_EXECUTED_DESCRIPTION_FINDING, "reproduction": "pytest tests/test_retry.py -> 1 failed"}

        self._record(finding)

        recorded = ReviewVerdict.objects.get(ticket=ticket, pr_id=_PR_ID)
        assert recorded.verdict == ReviewVerdict.Verdict.MERGE_SAFE
        assert recorded.structured_findings[0].kind == "nit"

    def test_a_description_finding_whose_reproduction_is_a_build_is_a_nit_too(self) -> None:
        ticket = _author_ticket()
        finding = {**_EXECUTED_DESCRIPTION_FINDING, "reproduction": "make test -> failed"}

        self._record(finding)

        recorded = ReviewVerdict.objects.get(ticket=ticket, pr_id=_PR_ID)
        assert recorded.verdict == ReviewVerdict.Verdict.MERGE_SAFE
        assert recorded.structured_findings[0].kind == "nit"

    def test_a_description_finding_with_no_reproduction_is_a_nit(self) -> None:
        ticket = _author_ticket()
        bare = {key: value for key, value in _EXECUTED_DESCRIPTION_FINDING.items() if key != "reproduction"}

        self._record(bare)

        assert self.error == "", self.error
        recorded = ReviewVerdict.objects.get(ticket=ticket, pr_id=_PR_ID)
        assert recorded.verdict == ReviewVerdict.Verdict.MERGE_SAFE
        assert recorded.structured_findings[0].kind == "nit"

    def test_a_code_blocking_finding_keeps_the_hold_and_stays_blocking(self) -> None:
        ticket = _author_ticket()

        self._record(_EXECUTED_DESCRIPTION_FINDING, _BLOCKING_CODE_FINDING)

        assert self.error == "", self.error
        recorded = ReviewVerdict.objects.get(ticket=ticket, pr_id=_PR_ID)
        assert recorded.verdict == ReviewVerdict.Verdict.HOLD
        kinds = {finding.summary: finding.kind for finding in recorded.structured_findings}
        assert kinds["retry loops"] == "blocking"
        assert kinds[str(_EXECUTED_DESCRIPTION_FINDING["summary"])] == "nit"

    def test_the_flip_to_merge_safe_still_needs_the_anti_vacuity_evidence(self) -> None:
        ticket = _author_ticket()

        self._record(_EXECUTED_DESCRIPTION_FINDING, with_anti_vacuity=False)

        assert "anti-vacuity recording refused" not in self.error
        _assert_the_gap_is_warned_and_the_merge_gate_refuses(ticket, "missing anti_vacuity")

    def test_the_description_nit_goes_to_the_nit_lane_and_never_posts_a_hold_note(self) -> None:
        ticket = _author_ticket()

        seams = self._record(_EXECUTED_DESCRIPTION_FINDING)

        assert self.error == "", self.error
        seams.inline.assert_not_called()
        seams.track.assert_called_once()
        points = seams.track.call_args.kwargs["points"]
        assert points == (NitPoint("", 0, str(_EXECUTED_DESCRIPTION_FINDING["summary"])),)
        ticket.refresh_from_db()
        assert ticket.extra["nit_publication"][_HEAD]["status"] == "published"


@dataclass(slots=True)
class _OneOpenPr:
    pr: PrSummary

    def list_open_prs(self, *, slug: str) -> list[PrSummary]:
        return [self.pr]


def _sweep_once(*, solo_overlay: bool, head: str = _HEAD, arm: bool = False) -> None:
    pr = PrSummary(
        slug=_SLUG,
        number=_PR_ID,
        head_sha=head,
        is_draft=False,
        has_changes_requested=False,
        url=_PR_URL,
        title=f"PR {_PR_ID}",
        author="souliane",
        same_repo=True,
    )
    scanner = PrSweepScanner(
        repos=(_SLUG,),
        api=_OneOpenPr(pr),
        keystone=Mock(),
        notifier=NullMergeNotifier(),
        overlay="teatree",
        solo_overlay=solo_overlay,
        self_identities=("souliane",),
        auto_review_dispatch=arm,
        review_dispatcher=AutoReviewTaskDispatcher() if arm else None,
    )
    with (
        declaring([entry("teatree", _SLUG)]),
        patch("teatree.core.review.head_provenance.repo_is_internal", return_value=True),
        patch("teatree.core.merge.ci_rollup.CodeHostQuery.pr_changed_paths", return_value=["src/a.py"]),
        patch("teatree.core.merge.ci_rollup.CodeHostQuery.required_checks_status", return_value="green"),
    ):
        scanner.scan()


class TestAnUngradedCriterionRecordsNothing(TestCase):
    """THE anti-vacuity pin: partial coverage must not resolve the review claim.

    A verdict recorded over a half-graded rubric retires the per-head claim and
    releases the lock, so nothing re-arms review — while the done-gate goes on
    refusing the merge for the PENDING criterion. The head is then unmergeable
    forever, with no reviewer left to fix it. The refusal has to come BEFORE the
    write, which is why coverage is a DB question only this actor can answer.
    """

    def test_stale_text_hash_records_neither_verdict_nor_grades(self) -> None:
        ticket = _author_ticket()
        task = _reviewing_task_via_dispatch()
        grades = _full_pass()
        grades[1]["text_hash"] = "0" * 12

        attempt = record_result_envelope(task, _envelope(grades=grades), phase="reviewing")

        assert attempt.error.startswith("malformed rubric_grades:")
        assert not ReviewVerdict.objects.filter(slug=_SLUG, pr_id=_PR_ID).exists()
        assert [c.status for c in _criteria(ticket)] == ["pending", "pending"]

    def test_a_verdict_that_grades_no_criterion_records_nothing(self) -> None:
        ticket = _author_ticket()
        task = _reviewing_task_via_dispatch()

        attempt = record_result_envelope(task, _envelope(), phase="reviewing")

        assert not ReviewVerdict.objects.filter(slug=_SLUG, pr_id=_PR_ID).exists()
        assert [c.status for c in _criteria(ticket)] == [
            RubricCriterion.Status.PENDING,
            RubricCriterion.Status.PENDING,
        ]
        assert MRReviewLock.objects.get(slug=_SLUG, pr_id=_PR_ID).state == MRReviewLock.State.REVIEW_DISPATCHED
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert "#0" in attempt.error
        assert "#1" in attempt.error

    def test_false_string_cannot_claim_no_new_tests(self) -> None:
        ticket = _author_ticket()
        task = _reviewing_task_via_dispatch()
        result = _envelope(grades=_full_pass())
        result["anti_vacuity"] = {"ac_coverage": "AC covered", "proven_tests": [], "no_new_tests": "false"}

        attempt = record_result_envelope(task, result, phase="reviewing")

        assert "anti-vacuity recording refused" not in attempt.error
        _assert_the_gap_is_warned_and_the_merge_gate_refuses(ticket, "no_new_tests must be true or false")

    def test_a_partial_grade_records_nothing(self) -> None:
        ticket = _author_ticket()
        task = _reviewing_task_via_dispatch()

        attempt = record_result_envelope(task, _envelope(grades=[_full_pass()[0]]), phase="reviewing")

        assert not ReviewVerdict.objects.filter(slug=_SLUG, pr_id=_PR_ID).exists()
        assert [c.status for c in _criteria(ticket)] == [
            RubricCriterion.Status.PENDING,
            RubricCriterion.Status.PENDING,
        ]
        assert MRReviewLock.objects.get(slug=_SLUG, pr_id=_PR_ID).state == MRReviewLock.State.REVIEW_DISPATCHED
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert "#1" in attempt.error
        assert "#0" not in attempt.error

    def test_a_non_list_grades_payload_records_nothing(self) -> None:
        ticket = _author_ticket()
        task = _reviewing_task_via_dispatch()

        attempt = record_result_envelope(
            task, _envelope_with_raw_grades({"ordinal": 0, "status": "pass"}), phase="reviewing"
        )

        assert not ReviewVerdict.objects.filter(slug=_SLUG, pr_id=_PR_ID).exists()
        assert [c.status for c in _criteria(ticket)] == [
            RubricCriterion.Status.PENDING,
            RubricCriterion.Status.PENDING,
        ]
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert '"rubric_grades" was a dict' in attempt.error


class TestAMalformedGradeItemRecordsNothing(TestCase):
    """A malformed ITEM takes the envelope refusal, never an exception.

    The container was normalised and the items were not, so a reviewer that returned
    ``["pass"]`` crashed the recorder instead of being refused. The traceback surfaced as
    an ``sdk_error`` no refusal marker matches, so ``transient_requeue`` withheld the
    corrective retry and one dispatch attempt burned per occurrence — three of them
    saturate the head and page the owner with a traceback instead of a diagnosis.
    """

    def _refused(self, payload: object) -> tuple[Ticket, Task, str]:
        ticket = _author_ticket()
        task = _reviewing_task_via_dispatch()
        attempt = record_result_envelope(task, _envelope_with_raw_grades(payload), phase="reviewing")
        return ticket, task, attempt.error

    def _assert_nothing_recorded(self, ticket: Ticket, task: Task, error: str) -> None:
        assert not ReviewVerdict.objects.filter(slug=_SLUG, pr_id=_PR_ID).exists()
        assert [c.status for c in _criteria(ticket)] == [
            RubricCriterion.Status.PENDING,
            RubricCriterion.Status.PENDING,
        ]
        assert MRReviewLock.objects.get(slug=_SLUG, pr_id=_PR_ID).state == MRReviewLock.State.REVIEW_DISPATCHED
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert is_recorder_refusal(error)

    def test_a_bare_string_item_is_refused_by_name(self) -> None:
        ticket, task, error = self._refused(["pass", "pass"])

        self._assert_nothing_recorded(ticket, task, error)
        assert "must be an object, not a str" in error

    def test_an_item_naming_the_wrong_status_field_is_refused_by_name(self) -> None:
        # Every criterion is COVERED, so this reaches the stamping loop the coverage
        # check guards — the shape refusal has to come from the normaliser itself.
        ticket, task, error = self._refused([{"ordinal": 0, "grade": "pass"}, {"ordinal": 1, "grade": "pass"}])

        self._assert_nothing_recorded(ticket, task, error)
        assert "needs an ordinal and a status" in error

    def test_a_non_integer_ordinal_is_refused_by_name(self) -> None:
        ticket, task, error = self._refused([{"ordinal": "first", "status": "pass"}])

        self._assert_nothing_recorded(ticket, task, error)
        assert "a grade ordinal must be an integer" in error


class TestARefusedGradeRollsTheVerdictBack(TestCase):
    def test_a_refused_grade_rolls_the_verdict_back(self) -> None:
        # Full coverage, so the pre-write check passes; the SECOND grade is an
        # uncited PASS the guarded factory refuses. Without the shared atomic the
        # verdict is already written and the claim already retired when that
        # refusal lands, so the head can never be re-reviewed.
        ticket = _author_ticket()
        task = _reviewing_task_via_dispatch()

        attempt = record_result_envelope(
            task,
            _envelope(
                grades=[
                    _full_pass()[0],
                    {**_full_pass()[1], "rationale": ""},
                ]
            ),
            phase="reviewing",
        )

        assert not ReviewVerdict.objects.filter(slug=_SLUG, pr_id=_PR_ID).exists()
        assert [c.status for c in _criteria(ticket)] == [
            RubricCriterion.Status.PENDING,
            RubricCriterion.Status.PENDING,
        ]
        assert MRReviewLock.objects.get(slug=_SLUG, pr_id=_PR_ID).state == MRReviewLock.State.REVIEW_DISPATCHED
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        # The guarded factory's own words: the coverage refusal one layer up quotes
        # `"rationale": "<what proves it>"` in its remediation, so the bare token is
        # satisfied by a normaliser that silently DROPPED this grade instead.
        assert "a PASS needs a rationale citing what proves the criterion" in attempt.error

    def test_a_maker_identity_records_neither_verdict_nor_grade(self) -> None:
        ticket = _author_ticket()
        task = _reviewing_task_via_dispatch()

        record_result_envelope(task, _envelope(grades=_full_pass(), reviewer="merge-loop"), phase="reviewing")

        assert not ReviewVerdict.objects.filter(slug=_SLUG, pr_id=_PR_ID).exists()
        assert [c.status for c in _criteria(ticket)] == [
            RubricCriterion.Status.PENDING,
            RubricCriterion.Status.PENDING,
        ]
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED

    def test_a_divergent_self_asserted_head_grades_nothing(self) -> None:
        ticket = _author_ticket()
        task = _reviewing_task_via_dispatch()

        record_result_envelope(task, _envelope(grades=_full_pass(), reviewed_sha="0" * 39 + "1"), phase="reviewing")

        assert not ReviewVerdict.objects.filter(slug=_SLUG, pr_id=_PR_ID).exists()
        assert [c.status for c in _criteria(ticket)] == [
            RubricCriterion.Status.PENDING,
            RubricCriterion.Status.PENDING,
        ]
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED


def _major_hold_envelope() -> dict[str, object]:
    result = _envelope(verdict="hold", reviewer="")
    verdict = result["review_verdict"]
    assert isinstance(verdict, dict)
    verdict["findings"] = [
        {
            "severity": "major",
            "summary": "fix the branch",
            "file": "a.py",
            "line": 1,
            "reproduction": "pytest test_branch.py: failed",
        }
    ]
    return result


def _second_reviewing_task_at(first_task: Task, head: str) -> Task:
    first_task.ticket.extra = {**first_task.ticket.extra, "reviewed_sha": head}
    first_task.ticket.save(update_fields=["extra"])
    second_task = Task.objects.create(ticket=first_task.ticket, session=first_task.session, phase="reviewing")
    second_task.claim(claimed_by="headless-reviewer")
    return second_task


@pytest.mark.usefixtures("readable_colleague_patch")
class TestDuplicateReviewTasksPreserveHolds(TestCase):
    def test_two_tasks_without_returned_identity_leave_first_hold_standing(self) -> None:
        _author_ticket(criteria=None)
        first_task = _reviewing_task_via_dispatch()
        assert record_result_envelope(first_task, _major_hold_envelope(), phase="reviewing").error == ""

        second_task = _second_reviewing_task_at(first_task, _HEAD)
        second_attempt = record_result_envelope(second_task, _envelope(reviewer=""), phase="reviewing")
        assert "standing HOLD verdicts unanswered" in second_attempt.error

        rows = list(ReviewVerdict.objects.for_pr(_SLUG, _PR_ID))
        assert len(rows) == 1
        assert {row.reviewer_identity for row in rows} == {assigned_reviewer_identity(_PR_ID)}
        held = ReviewVerdict.objects.latest_for_pr(_SLUG, _PR_ID)
        assert held is not None
        assert held.stands_as_hold()
        assert held.structured_findings[0].summary == "fix the branch"
        assert verdict_at(ReviewTarget(slug=_SLUG, pr_id=_PR_ID, head_sha=_HEAD, claim_head_sha=_HEAD)) is not None
        state = ReviewVerdict.objects.effective_state_at(slug=_SLUG, pr_id=_PR_ID, head_sha=_HEAD)
        assert state is HeadVerdictState.HOLD

    def test_a_pass_at_a_fix_head_under_the_same_identity_leaves_the_old_hold_standing(self) -> None:
        _author_ticket(criteria=None)
        first_task = _reviewing_task_via_dispatch()
        assert record_result_envelope(first_task, _major_hold_envelope(), phase="reviewing").error == ""

        second_task = _second_reviewing_task_at(first_task, _FIX_HEAD)
        second_attempt = record_result_envelope(
            second_task, _envelope(reviewer="", reviewed_sha=_FIX_HEAD), phase="reviewing"
        )

        assert second_attempt.error == ""
        rows = list(ReviewVerdict.objects.for_pr(_SLUG, _PR_ID))
        assert {row.reviewed_sha for row in rows} == {_HEAD, _FIX_HEAD}
        assert {row.reviewer_identity for row in rows} == {assigned_reviewer_identity(_PR_ID)}
        fix_state = ReviewVerdict.objects.effective_state_at(slug=_SLUG, pr_id=_PR_ID, head_sha=_FIX_HEAD)
        assert fix_state is HeadVerdictState.MERGE_SAFE
        old_holds = ReviewVerdict.objects.unreconciled_holds_at(slug=_SLUG, pr_id=_PR_ID, head_sha=_HEAD)
        assert [hold.structured_findings[0].summary for hold in old_holds] == ["fix the branch"]


def _first_review_holds() -> ReviewVerdict:
    _author_ticket(criteria=None)
    assert record_result_envelope(_reviewing_task_via_dispatch(), _major_hold_envelope(), phase="reviewing").error == ""
    return ReviewVerdict.objects.get(slug=_SLUG, pr_id=_PR_ID, reviewed_sha=_HEAD)


def _assigned_in_the_brief(task: Task) -> str:
    (assigned,) = set(re.findall(r'"reviewer_identity": "([^"]+)"', "\n".join(phase_specific_lines(task, []))))
    return assigned


def _answering_pass(hold: ReviewVerdict, *, reviewer: str) -> dict[str, object]:
    result = _envelope(reviewer=reviewer)
    verdict = result["review_verdict"]
    assert isinstance(verdict, dict)
    verdict["hold_dispositions"] = [
        {
            "hold_id": hold.pk,
            "points": [
                {
                    "index": 0,
                    "classification": "disproved_premise",
                    "citation": "the branch is exercised at this head",
                    "counter_reproduction": {
                        "command": "pytest tests/test_branch.py -k branch",
                        "observed_result": "1 passed in 0.02s at this head",
                    },
                }
            ],
        }
    ]
    return result


@pytest.mark.usefixtures("readable_colleague_patch")
class TestAHeldHeadIsAnsweredByAReviewOfAnotherIdentity(TestCase):
    def _held_head(self) -> tuple[ReviewVerdict, Task]:
        hold = _first_review_holds()
        first_task = AutoReviewDispatch.objects.get(slug=_SLUG, pr_id=_PR_ID, head_sha=_HEAD).task
        assert first_task is not None
        return hold, _second_reviewing_task_at(first_task, _HEAD)

    def test_the_second_review_of_a_held_head_clears_the_hold_with_a_disposition(self) -> None:
        hold, second_task = self._held_head()
        assigned = _assigned_in_the_brief(second_task)
        assert assigned != hold.reviewer_identity
        assert is_independent_reviewer_identity(assigned)

        attempt = record_result_envelope(second_task, _answering_pass(hold, reviewer=assigned), phase="reviewing")

        assert attempt.error == "", attempt.error
        (disposition,) = ReviewHoldDisposition.objects.filter(hold=hold)
        assert disposition.clearing_verdict.reviewer_identity == assigned
        assert ReviewVerdict.objects.unreconciled_holds_at(slug=_SLUG, pr_id=_PR_ID, head_sha=_HEAD) == []
        state = ReviewVerdict.objects.effective_state_at(slug=_SLUG, pr_id=_PR_ID, head_sha=_HEAD)
        assert state is HeadVerdictState.MERGE_SAFE

    def test_a_reviewer_that_returns_the_hold_reviewers_identity_is_recorded_under_the_assigned_one(self) -> None:
        hold, second_task = self._held_head()
        assigned = _assigned_in_the_brief(second_task)

        attempt = record_result_envelope(
            second_task, _answering_pass(hold, reviewer=hold.reviewer_identity), phase="reviewing"
        )

        assert attempt.error == "", attempt.error
        (disposition,) = ReviewHoldDisposition.objects.filter(hold=hold)
        assert disposition.clearing_verdict.reviewer_identity == assigned

    def test_a_second_review_that_answers_nothing_leaves_the_hold_standing_and_records_nothing(self) -> None:
        hold, second_task = self._held_head()

        attempt = record_result_envelope(second_task, _envelope(reviewer=""), phase="reviewing")

        assert "standing HOLD verdicts unanswered" in attempt.error
        assert HOLD_DISPOSITIONS_SHAPE in attempt.error
        assert list(ReviewVerdict.objects.for_pr(_SLUG, _PR_ID)) == [hold]
        assert not ReviewHoldDisposition.objects.exists()

    def test_a_merge_safe_review_over_an_unanswered_hold_is_retried_once_with_the_refusal(self) -> None:
        _hold, second_task = self._held_head()
        attempt = record_result_envelope(second_task, _envelope(reviewer=""), phase="reviewing")
        Ticket.objects.filter(pk=second_task.ticket_id).update(state=Ticket.State.TESTED)

        assert requeue_transient_failed() == 1

        second_task.refresh_from_db()
        assert second_task.status == Task.Status.PENDING
        assert HOLD_DISPOSITIONS_SHAPE in second_task.execution_reason
        assert attempt.error.partition(":")[0] in second_task.execution_reason


@pytest.mark.usefixtures("readable_colleague_patch")
class TestTheSweepArmsOneAnsweringReviewOverAStandingHold(TestCase):
    def _armed_task(self) -> Task:
        task = AutoReviewDispatch.objects.get(slug=_SLUG, pr_id=_PR_ID, head_sha=_HEAD).task
        assert task is not None
        return task

    def _pending_reviews(self) -> list[Task]:
        return list(Task.objects.filter(phase="reviewing", status=Task.Status.PENDING))

    def test_the_sweep_arms_one_review_whose_answer_clears_the_hold(self) -> None:
        hold = _first_review_holds()
        assert self._pending_reviews() == []

        _sweep_once(solo_overlay=True, arm=True)

        assert self._pending_reviews() == [self._armed_task()]
        task = self._armed_task()
        task.claim(claimed_by="headless-reviewer")
        assigned = _assigned_in_the_brief(task)
        assert assigned == f"{assigned_reviewer_identity(_PR_ID)}-answered-{hold.pk}"
        assert task.parent_task is None
        attempt = record_result_envelope(task, _answering_pass(hold, reviewer=assigned), phase="reviewing")
        assert attempt.error == "", attempt.error
        state = ReviewVerdict.objects.effective_state_at(slug=_SLUG, pr_id=_PR_ID, head_sha=_HEAD)
        assert state is HeadVerdictState.MERGE_SAFE

    def test_a_second_pass_of_the_sweep_arms_no_other_review(self) -> None:
        _first_review_holds()
        _sweep_once(solo_overlay=True, arm=True)
        armed = self._pending_reviews()

        _sweep_once(solo_overlay=True, arm=True)

        assert self._pending_reviews() == armed
        assert AutoReviewDispatch.objects.get(slug=_SLUG, pr_id=_PR_ID, head_sha=_HEAD).attempts == 2

    def test_an_answering_review_that_holds_again_is_followed_by_no_third_review(self) -> None:
        _first_review_holds()
        _sweep_once(solo_overlay=True, arm=True)
        task = self._armed_task()
        task.claim(claimed_by="headless-reviewer")
        assert record_result_envelope(task, _major_hold_envelope(), phase="reviewing").error == ""
        assert len(ReviewVerdict.objects.unreconciled_holds_at(slug=_SLUG, pr_id=_PR_ID, head_sha=_HEAD)) == 2
        reviews = Task.objects.filter(phase="reviewing").count()

        _sweep_once(solo_overlay=True, arm=True)
        _sweep_once(solo_overlay=False, arm=True)

        assert Task.objects.filter(phase="reviewing").count() == reviews
        assert AutoReviewDispatch.objects.get(slug=_SLUG, pr_id=_PR_ID, head_sha=_HEAD).attempts == 2

    def test_a_pushed_head_starts_the_ordinary_lap_under_the_per_pr_identity(self) -> None:
        _first_review_holds()

        _sweep_once(solo_overlay=True, head=_FIX_HEAD, arm=True)

        pushed = AutoReviewDispatch.objects.get(slug=_SLUG, pr_id=_PR_ID, head_sha=_FIX_HEAD)
        assert pushed.attempts == 1
        assert pushed.task is not None
        assert f"ASSIGNED as `{assigned_reviewer_identity(_PR_ID)}`" in pushed.task.execution_reason
        assert AutoReviewDispatch.objects.get(slug=_SLUG, pr_id=_PR_ID, head_sha=_HEAD).attempts == 1


class TestAFailGradeIsRecordedAndNoBypassOverridesIt(TestCase):
    def test_hold_with_a_fail_grade_is_recorded_and_the_bypass_never_overrides_it(self) -> None:
        ticket = _author_ticket()
        task = _reviewing_task_via_dispatch()

        attempt = record_result_envelope(
            task,
            _envelope(
                verdict="hold",
                grades=[
                    _full_pass()[0],
                    {**_full_pass()[1], "status": "fail", "rationale": "the recorder ignores the second criterion"},
                ],
            ),
            phase="reviewing",
        )

        assert attempt.error == ""
        recorded = ReviewVerdict.objects.get(slug=_SLUG, pr_id=_PR_ID, reviewed_sha=_HEAD)
        assert not recorded.is_merge_safe()
        assert [c.status for c in _criteria(ticket)] == [RubricCriterion.Status.PASS, RubricCriterion.Status.FAIL]

        PlanArtifact.record_bypass(
            ticket=ticket, plan_text="[audited bypass by tests] nothing to declare", recorded_by="a-human"
        )
        with pytest.raises(RubricNotSatisfiedError, match="graded FAIL"):
            check_rubric_satisfied(ticket, _HEAD, transition="merge")


class TestOutsideTheGatesSubjectNoGradesAreOwed(TestCase):
    """A direct dispatch with no owner cannot grade a rubric it cannot resolve."""

    def test_a_pr_no_ticket_owns_requires_no_grades(self) -> None:
        # Direct dispatch bypasses the production adapter's ticket adoption.
        task = _reviewing_task_via_dispatch()

        attempt = record_result_envelope(task, _envelope(), phase="reviewing")

        assert attempt.error == ""
        task.refresh_from_db()
        assert task.status == Task.Status.COMPLETED
        assert ReviewVerdict.objects.filter(slug=_SLUG, pr_id=_PR_ID, reviewed_sha=_HEAD).exists()

    def test_a_rubric_less_ticket_requires_no_grades(self) -> None:
        ticket = _author_ticket(criteria=None)
        task = _reviewing_task_via_dispatch()
        RoundMetric.objects.open(kind="review", ticket=ticket, subject=_HEAD, size=0, detail={"case": "full"})

        attempt = record_result_envelope(task, _envelope(), phase="reviewing")

        assert attempt.error == ""
        task.refresh_from_db()
        assert task.status == Task.Status.COMPLETED
        assert ReviewVerdict.objects.filter(slug=_SLUG, pr_id=_PR_ID, reviewed_sha=_HEAD).exists()
        assert Rubric.objects.active_for_ticket(ticket) is None
        assert RoundMetric.objects.get(ticket=ticket, subject=_HEAD).outcome == "merge_safe"

    def test_a_malformed_grade_on_a_rubric_less_ticket_still_records_the_verdict(self) -> None:
        # The per-item refusal is scoped to a rubric that EXISTS: with none, no grade is
        # ever stamped, so refusing here would refuse a verdict that owes no grades.
        ticket = _author_ticket(criteria=None)
        task = _reviewing_task_via_dispatch()

        attempt = record_result_envelope(task, _envelope_with_raw_grades(["pass"]), phase="reviewing")

        assert attempt.error == ""
        task.refresh_from_db()
        assert task.status == Task.Status.COMPLETED
        assert ReviewVerdict.objects.filter(slug=_SLUG, pr_id=_PR_ID, reviewed_sha=_HEAD).exists()
        assert Rubric.objects.active_for_ticket(ticket) is None


class TestAPhaseOutsideTheGradedSetOwesNoGrades(TestCase):
    """This seam's OWN phase narrowing, which ``ticket_gates`` knows nothing about."""

    def test_e2e_reviewing_owes_no_grades_because_its_brief_never_shows_them(self) -> None:
        # The e2e brief carries no rubric block, so requiring grades refuses a
        # checklist the reviewer was never handed.
        ticket = _author_ticket()
        task = _reviewing_task_via_dispatch()
        task.phase = "e2e_reviewing"
        task.save(update_fields=["phase"])

        attempt = record_result_envelope(task, _envelope(), phase="e2e_reviewing")

        assert attempt.error == ""
        assert ReviewVerdict.objects.filter(slug=_SLUG, pr_id=_PR_ID, reviewed_sha=_HEAD).exists()
        assert [c.status for c in _criteria(ticket)] == [
            RubricCriterion.Status.PENDING,
            RubricCriterion.Status.PENDING,
        ]

    def test_grades_on_a_non_review_phase_are_never_read(self) -> None:
        ticket = _author_ticket()
        task = _reviewing_task_via_dispatch()

        record_result_envelope(task, {"summary": "coded it", **_envelope(grades=_full_pass())}, phase="coding")

        assert not ReviewVerdict.objects.filter(slug=_SLUG, pr_id=_PR_ID).exists()
        assert [c.status for c in _criteria(ticket)] == [
            RubricCriterion.Status.PENDING,
            RubricCriterion.Status.PENDING,
        ]


def _reviewer_task(phase: str) -> Task:
    """A reviewer-role task on the PR ticket whose ``reviewed_sha`` names the dispatched head — no dispatch row."""
    ticket = Ticket.objects.create(
        issue_url=_PR_URL, role=Ticket.Role.REVIEWER, overlay="t3-teatree", extra={"reviewed_sha": _HEAD}
    )
    task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase=phase)
    task.claim(claimed_by="review-agent")
    return task


class TestReadOnlyVenueLimit(TestCase):
    @staticmethod
    def _assert_venue_limit(phase: str) -> None:
        if phase == "planning":
            ticket = Ticket.objects.create(overlay="t3-teatree", role=Ticket.Role.AUTHOR)
            task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase=phase)
            task.claim(claimed_by="planner-agent")
        else:
            task = _reviewer_task(phase)
        result = {"summary": "Venue could not verify the work", "review_venue_limit": {"limits": ["CI unreadable"]}}

        attempt = record_result_envelope(task, result, phase=phase, usage=AttemptUsage())

        assert attempt.error == "review_venue_limit: CI unreadable"
        assert not ReviewVerdict.objects.filter(slug=_SLUG, pr_id=_PR_ID).exists()

    def test_planning_reports_a_venue_limit_without_a_verdict(self) -> None:
        self._assert_venue_limit("planning")

    def test_critic_reports_a_venue_limit_without_a_verdict(self) -> None:
        self._assert_venue_limit("critic_reviewing")


_FIX_RECORD = {
    "root_cause": "the review recorder never wrote the record the DoD gate reads",
    "evidence": "a fix PR merged without a coding envelope left extra['fix_record'] empty",
    "regression_test": "tests/teatree_agents/test_review_envelope_recorder.py::TestAMergeSafeReviewRecordsTheFixRecord",
    "recurrence_fingerprint": "review_envelope_recorder:no_fix_record_writer",
}


class TestAMergeSafeReviewRecordsTheFixRecord(TestCase):
    def _fix_ticket(self) -> Ticket:
        ticket = _author_ticket()
        Ticket.objects.filter(pk=ticket.pk).update(kind=Ticket.Kind.FIX)
        return ticket

    def _review(self, *, verdict: str = "merge_safe", record: dict[str, str]) -> tuple[Task, str]:
        result = _envelope(grades=_full_pass(), verdict=verdict)
        result["fix_record"] = record
        task = _reviewing_task_via_dispatch()
        return task, record_result_envelope(task, result, phase="reviewing").error

    def test_merge_safe_lands_the_record_on_the_gated_ticket_not_the_reviewer_row(self) -> None:
        ticket = self._fix_ticket()

        task, error = self._review(record=dict(_FIX_RECORD))

        assert error == ""
        ticket.refresh_from_db()
        task.ticket.refresh_from_db()
        assert ticket.extra["fix_record"] == _FIX_RECORD
        assert "fix_record" not in task.ticket.extra

    def test_a_record_returned_for_a_feature_ticket_is_kept_like_the_coders_is(self) -> None:
        ticket = _author_ticket()

        _task, error = self._review(record=dict(_FIX_RECORD))

        assert error == ""
        ticket.refresh_from_db()
        assert ticket.extra["fix_record"] == _FIX_RECORD

    def test_a_hold_records_no_fix_record(self) -> None:
        ticket = self._fix_ticket()

        _task, error = self._review(verdict="hold", record=dict(_FIX_RECORD))

        assert error == ""
        ticket.refresh_from_db()
        assert "fix_record" not in ticket.extra

    def test_a_malformed_record_is_refused_before_any_verdict(self) -> None:
        self._fix_ticket()

        _task, error = self._review(record={"root_cause": "only one field"})

        assert error.startswith(MALFORMED_FIX_RECORD_PREFIX)
        assert not ReviewVerdict.objects.filter(slug=_SLUG, pr_id=_PR_ID).exists()

    def test_a_record_without_a_root_cause_is_refused(self) -> None:
        self._fix_ticket()
        record = {key: value for key, value in _FIX_RECORD.items() if key != "root_cause"}
        _task, error = self._review(record=record)
        assert "root_cause" in error


class TestAReviewOnAnIssueAnchoredTicketRecordsOnItsOwnPr(TestCase):
    """No dispatch row, the ticket keyed on its issue, the PR recorded on it."""

    def _task(self, *, prs: int) -> Task:
        ticket = Ticket.objects.create(
            overlay="t3-teatree",
            issue_url=f"https://gitlab.com/{_SLUG}/-/issues/72",
            state=Ticket.State.TESTED,
        )
        for offset in range(prs):
            pr_id = _PR_ID + offset
            PullRequest.objects.create(
                ticket=ticket, url=f"https://gitlab.com/{_SLUG}/-/merge_requests/{pr_id}", repo=_SLUG, iid=str(pr_id)
            )
        task = Task.objects.create(
            ticket=ticket, session=Session.objects.create(ticket=ticket, agent_id="review"), phase="reviewing"
        )
        task.claim(claimed_by="headless-reviewer")
        # The review was claimed before the ticket moved on to request a human review of its PR.
        Ticket.objects.filter(pk=ticket.pk).update(state=Ticket.State.REVIEW_REQUESTED)
        return task

    def _record(self, task: Task, *, live_head: str = _HEAD) -> str:
        with patch(
            "teatree.core.review.verdict_head_binding.live_head_at",
            return_value=LiveHeadRead(sha=live_head, unreadable=False),
        ):
            return record_result_envelope(task, _envelope(verdict="hold"), phase="reviewing").error

    def test_a_hold_lands_on_the_tickets_one_live_pr_at_the_live_head(self) -> None:
        task = self._task(prs=1)

        assert self._record(task) == ""

        verdict = ReviewVerdict.objects.get(slug=_SLUG, pr_id=_PR_ID)
        assert (verdict.verdict, verdict.reviewed_sha, verdict.ticket_id) == ("hold", _HEAD, task.ticket_id)

    def test_a_verdict_that_fits_no_single_pr_is_refused_loudly(self) -> None:
        task = self._task(prs=2)

        error = self._record(task)

        assert error.startswith(REVIEW_UNRECORDABLE_PREFIX)
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert not ReviewVerdict.objects.exists()

    def test_a_pre_pr_self_review_keeps_its_verdict_on_the_attempt(self) -> None:
        task = self._task(prs=0)

        assert self._record(task) == ""
        assert not ReviewVerdict.objects.exists()

    def test_a_reviewer_who_judged_a_head_the_pr_no_longer_points_at_records_nothing(self) -> None:
        task = self._task(prs=1)

        assert self._record(task, live_head="9" * 40) != ""
        assert not ReviewVerdict.objects.exists()


def _graded(envelope: dict[str, object]) -> dict[str, object]:
    verdict = envelope["review_verdict"]
    assert isinstance(verdict, dict)
    verdict["rubric_grades"] = _full_pass()
    return envelope


class TestAnAuthorTicketsOwnReviewAnswersItsStandingHold(TestCase):
    """A product MR: the author ticket reviews its own PR, no dispatch ledger row exists, and the head is held."""

    def _held_ticket(self) -> tuple[Ticket, ReviewVerdict]:
        ticket = Ticket.objects.create(
            overlay="t3-teatree",
            issue_url=f"https://gitlab.com/{_SLUG}/-/issues/72",
            state=Ticket.State.TESTED,
            extra={"reviewed_sha": _HEAD},
        )
        PullRequest.objects.create(ticket=ticket, url=_PR_URL, repo=_SLUG, iid=str(_PR_ID))
        PlanArtifact.record(
            ticket=ticket,
            plan_text="answer the held head",
            recorded_by="planner",
            base_sha=_BASE,
            adequacy=_planned_adequacy(_AC),
        )
        assert self._record(self._review_of(ticket), _graded(_major_hold_envelope())) == ""
        return ticket, ReviewVerdict.objects.get(slug=_SLUG, pr_id=_PR_ID, reviewed_sha=_HEAD)

    @staticmethod
    def _review_of(ticket: Ticket) -> Task:
        session = Session.objects.create(ticket=ticket, agent_id="review")
        task = Task.objects.create(ticket=ticket, session=session, phase="reviewing")
        task.claim(claimed_by="headless-reviewer")
        return task

    @staticmethod
    def _record(task: Task, envelope: dict[str, object]) -> str:
        with patch(
            "teatree.core.review.verdict_head_binding.live_head_at",
            return_value=LiveHeadRead(sha=_HEAD, unreadable=False),
        ):
            return record_result_envelope(task, envelope, phase="reviewing").error

    def test_the_next_review_of_the_held_head_is_assigned_an_identity_no_hold_carries(self) -> None:
        ticket, hold = self._held_ticket()

        assigned = _assigned_in_the_brief(self._review_of(ticket))

        assert assigned == f"{assigned_reviewer_identity(_PR_ID)}-answered-{hold.pk}"

    def test_the_next_review_of_the_held_head_clears_the_hold_and_the_ticket_may_request_review(self) -> None:
        ticket, hold = self._held_ticket()
        second = self._review_of(ticket)
        assigned = _assigned_in_the_brief(second)

        assert self._record(second, _graded(_answering_pass(hold, reviewer=assigned))) == ""

        (disposition,) = ReviewHoldDisposition.objects.filter(hold=hold)
        assert disposition.clearing_verdict.reviewer_identity == assigned
        state = ReviewVerdict.objects.effective_state_at(slug=_SLUG, pr_id=_PR_ID, head_sha=_HEAD)
        assert state is HeadVerdictState.MERGE_SAFE
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.SELF_REVIEWED
        assert check_reviewed_state(ticket) == ""
        assert not AutoReviewDispatch.objects.exists()


@pytest.fixture
def readable_colleague_patch() -> Iterator[None]:
    with publishing_to(ColleagueForge(head=_HEAD)):
        yield


class TestAHoldOnAColleaguePrIsPostedInline(TestCase):
    """A worker has no ``T3_OVERLAY_NAME``: the overlay comes from the ticket, and every finding lands inline."""

    def test_a_blocker_and_a_nit_are_two_inline_comments_and_one_owner_dm(self) -> None:
        _author_ticket()
        result = _envelope(grades=_full_pass(), verdict="hold")
        verdict = result["review_verdict"]
        assert isinstance(verdict, dict)
        verdict["findings"] = [
            {
                "severity": "blocker",
                "kind": "blocking",
                "summary": "the retry never ends",
                "file": "a.py",
                "line": 3,
                "basis": "executed",
                "reproduction": "pytest test_a.py: failed",
            },
            {"severity": "nit", "kind": "nit", "summary": "rename helper", "file": "a.py", "line": 5},
        ]
        forge = ColleagueForge(head=_HEAD)
        seed_permitting_posture()
        ConfigSetting.objects.set_value("send_proxy_allowlist", [f"gitlab:{_SLUG}"])
        with (
            patch.dict("os.environ", {"T3_OVERLAY_NAME": ""}),
            patch("teatree.core.gates.privacy_gate.overlay_privacy_rules", return_value=([], [])),
            patch("teatree.core.gates.privacy_gate._registered_overlay_rules_union", return_value=([], [])),
            patch("teatree.core.backend_factory.code_host_from_overlay", return_value=None),
            patch("teatree.core.review.verdict_findings_publish.pr_web_url_for_repo_slug", return_value=_PR_URL),
            patch("teatree.core.review.verdict_findings_publish.get_backend_provider") as hold_provider,
            patch("teatree.core.review.nit_publish.get_backend_provider") as nit_provider,
            patch("teatree.core.review.verdict_findings_publish.confirmed_self_identity_set", return_value={"alice"}),
            proof_reads(own=False, identities={"alice"}),
            patch("teatree.core.notify.notify_user") as dm,
            self.captureOnCommitCallbacks(execute=True),
        ):
            hold_provider.return_value.get_code_host_for_url.return_value = forge
            nit_provider.return_value.get_code_host_for_url.return_value = forge
            attempt = record_result_envelope(_reviewing_task_via_dispatch(), result, phase="reviewing")

        assert attempt.error == ""
        posted = {
            (comment.path, comment.line): comment.body.splitlines()[0]
            for review in forge.reviews
            for comment in review.comments
        }
        assert posted == {("a.py", 3): "the retry never ends", ("a.py", 5): "Nit: rename helper"}
        assert dm.call_count == 1


def _assert_the_gap_is_warned_and_the_merge_gate_refuses(ticket: Ticket, gap: str) -> None:
    ticket.refresh_from_db()
    assert "anti-vacuity proof not recorded" in ticket.context
    assert gap in ticket.context
    with pytest.raises(AntiVacuityAttestationError):
        check_anti_vacuity_attestation(ticket, _HEAD, transition="merge")


def _colleague_hold(summary: str, *, reproduction: str = "") -> dict[str, object]:
    result = _envelope(grades=[], verdict="hold")
    verdict = result["review_verdict"]
    assert isinstance(verdict, dict)
    verdict["findings"] = [
        {
            "severity": "major",
            "kind": "blocking",
            "basis": "executed",
            "summary": summary,
            "file": "settings.toml",
            "line": 19,
            "reproduction": reproduction,
        },
        {"severity": "low", "kind": "nit", "summary": "Rename the helper.", "file": "settings.toml", "line": 20},
    ]
    return result


@pytest.mark.usefixtures("readable_colleague_patch")
class TestAColleagueReviewNeverHoldsOnABlockerItCannotPost(TestCase):
    """A review held on a blocker the comment checks refuse goes back to the reviewer instead of losing it."""

    def _refused(self, summary: str) -> None:
        task = _reviewer_task("reviewing")

        with patch("teatree.core.review.verdict_findings_publish.publish_on_record") as publish:
            attempt = record_result_envelope(task, _colleague_hold(summary), phase="reviewing", usage=AttemptUsage())

        assert is_comment_check_refusal(attempt.error), attempt.error
        assert "reword the blocking finding" in attempt.error
        assert not ReviewVerdict.objects.filter(slug=_SLUG, pr_id=_PR_ID).exists()
        publish.assert_not_called()

    def test_comment_refusals_reach_the_open_review_session_before_recording(self) -> None:
        task = _reviewer_task("reviewing")
        for summary, expected in (
            ("The teatree check on this line will refuse the timeout.", "names the machinery"),
            ("The export branch is missing.", "unbacked claim"),
        ):
            with self.subTest(summary=summary):
                outcome = HarnessOutcome(json.dumps(_colleague_hold(summary)), result_message(), None)

                follow_up = refusal_follow_up(task, outcome, phase=task.phase, harness="", route_candidate_index=None)

                assert follow_up is not None
                assert expected in follow_up.prompt
                assert not task.attempts.exists()
                assert not ReviewVerdict.objects.filter(slug=_SLUG, pr_id=_PR_ID).exists()

    def test_an_unbacked_claim_goes_back_to_the_reviewer_and_no_verdict_is_recorded(self) -> None:
        self._refused("The export branch named in the description does not exist on the other repository.")

    def test_a_tracker_id_beside_coordination_wording_goes_back_to_the_reviewer(self) -> None:
        self._refused("The timeout differs from the export; check with the export owner as 3a3a3a3a did for !120.")

    def test_a_blocker_on_the_authors_todo_goes_back_to_the_reviewer_before_any_verdict(self) -> None:
        task = _reviewer_task("reviewing")
        host = Mock()
        host.get_pr_file_diffs.return_value = {
            "settings.toml": "@@ -17,0 +18,3 @@\n+a\n+# TODO: raise the timeout\n+b\n"
        }

        with (
            patch("teatree.core.review.verdict_findings_publish._resolve_backend", return_value=host),
            patch("teatree.core.review.verdict_findings_publish.publish_on_record", return_value=(False, "")),
        ):
            attempt = record_result_envelope(
                task,
                _colleague_hold("This timeout is too short for the export."),
                phase="reviewing",
                usage=AttemptUsage(),
            )

        assert is_comment_check_refusal(attempt.error), attempt.error
        assert "TODO-anchored blocker" in attempt.error
        assert not ReviewVerdict.objects.filter(slug=_SLUG, pr_id=_PR_ID).exists()

    def test_the_nits_of_a_hold_are_published_even_when_its_blockers_are_withheld(self) -> None:
        task = _reviewer_task("reviewing")
        result = _colleague_hold("The description names an export branch the other repository has never had.")
        withheld = (False, "  findings NOT posted (gate): the posting gate refused")

        with (
            patch("teatree.core.review.verdict_findings_publish.publish_on_record", return_value=withheld),
            patch("teatree.agents.review_envelope_nits.publish_review_nits_with_recovery", return_value="") as nits,
            self.captureOnCommitCallbacks(execute=True),
        ):
            attempt = record_result_envelope(task, result, phase="reviewing", usage=AttemptUsage())

        assert attempt.error == ""
        nits.assert_called_once()

    def test_a_postable_blocker_is_recorded_and_published(self) -> None:
        task = _reviewer_task("reviewing")
        result = _colleague_hold(
            "The description names an export branch the other repository has never had.",
            reproduction="forge read of the branch -> HTTP 404; control branch main -> found",
        )

        with (
            patch(
                "teatree.core.review.verdict_findings_publish.publish_on_record", return_value=(True, "ok")
            ) as publish,
            patch("teatree.agents.review_envelope_nits.publish_review_nits_with_recovery", return_value=""),
            self.captureOnCommitCallbacks(execute=True),
        ):
            attempt = record_result_envelope(task, result, phase="reviewing", usage=AttemptUsage())

        assert attempt.error == ""
        assert publish.call_args.kwargs == {"include_nits": False, "answered_carries": False}
        task.ticket.refresh_from_db()
        assert task.ticket.extra["findings_publication"][_HEAD]["published"] is True


class TestTheOpenReviewSession(TransactionTestCase):
    def setUp(self) -> None:
        self.host = Mock()
        self.host.get_pr_file_diffs.return_value = {"settings.toml": "@@ -18 +19 @@\n-a\n+b\n"}
        self.enterContext(
            patch("teatree.core.review.verdict_findings_publish._resolve_backend", return_value=self.host)
        )
        self.enterContext(patch("teatree.agents.live_idle.STANDARD_IDLE_POLICY", IdlePolicy(window_seconds=0.0)))

    def test_returning_the_same_wording_exhausts_its_correction_in_the_open_session(self) -> None:
        task = _reviewer_task("reviewing")
        refused = _colleague_hold("The export branch is missing.")
        with fake_sdk([*success_stream(refused), *success_stream(refused), *success_stream(refused)]) as session:
            attempt = run_agent(task, phase=task.phase, overlay_skill_metadata={})

        assert len(session.prompts) == 2, attempt.error
        assert "unbacked claim" in session.prompts[1]
        assert is_comment_check_refusal(attempt.error)
        assert not ReviewVerdict.objects.filter(slug=_SLUG, pr_id=_PR_ID).exists()

    def test_corrected_wording_records_from_the_open_session(self) -> None:
        task = _reviewer_task("reviewing")
        refused = _colleague_hold("The export branch is missing.")
        corrected = _colleague_hold("The checkout command exits before the dependency is installed.")
        with (
            fake_sdk([*success_stream(refused), *success_stream(corrected)]) as session,
            patch("teatree.core.review.verdict_findings_publish.publish_on_record", return_value=(True, "")),
        ):
            attempt = run_agent(task, phase=task.phase, overlay_skill_metadata={})

        assert len(session.prompts) == 2, attempt.error
        assert "unbacked claim" in session.prompts[1]
        assert not attempt.error
        assert ReviewVerdict.objects.get(slug=_SLUG, pr_id=_PR_ID).structured_findings[0].summary == (
            "The checkout command exits before the dependency is installed."
        )

    def test_an_unreadable_diff_holds_the_review_without_spending_another_turn(self) -> None:
        task = _reviewer_task("reviewing")
        review = _colleague_hold("This timeout is too short for the export.")
        self.host.get_pr_file_diffs.side_effect = OSError("diff unavailable")
        with fake_sdk([*success_stream(review), *success_stream(review)]) as session:
            attempt = run_agent(task, phase=task.phase, overlay_skill_metadata={})

        assert self.host.get_pr_file_diffs.called
        assert not ReviewVerdict.objects.filter(slug=_SLUG, pr_id=_PR_ID).exists()
        assert len(session.prompts) == 1, attempt.error
        assert "could not read the diff" in attempt.error
        assert is_environmental(attempt.failure_kind)

    def test_an_unreadable_live_head_takes_precedence_over_a_wording_refusal(self) -> None:
        task = _reviewer_task("reviewing")
        review = _colleague_hold("The export branch is missing.")
        verdict = review["review_verdict"]
        assert isinstance(verdict, dict)
        verdict["reviewed_sha"] = _FIX_HEAD
        with (
            fake_sdk([*success_stream(review), *success_stream(review)]) as session,
            patch(
                "teatree.core.review.verdict_head_binding.live_head_at",
                return_value=LiveHeadRead(sha="", unreadable=True),
            ),
        ):
            attempt = run_agent(task, phase=task.phase, overlay_skill_metadata={})

        assert not ReviewVerdict.objects.filter(slug=_SLUG, pr_id=_PR_ID).exists()
        assert len(session.prompts) == 1, attempt.error
        assert "forge could not confirm" in attempt.error
        assert is_environmental(attempt.failure_kind)

    def test_the_recorder_and_open_session_use_the_same_preparation(self) -> None:
        for reader in (record_returned_review_envelope, refusal_follow_up):
            with self.subTest(reader=reader.__name__):
                tree = ast.parse(inspect.getsource(reader))
                calls = {
                    node.func.id
                    for node in ast.walk(tree)
                    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                }
                assert "prepare_review_envelope" in calls

    def test_nit_and_blocker_preparation_share_the_publication_url_lookup(self) -> None:
        tree = ast.parse(inspect.getsource(review_envelope_nits))
        lookup_owners = [
            node.name
            for node in tree.body
            if isinstance(node, ast.FunctionDef)
            and any(
                isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == "pr_url_for_nits"
                for call in ast.walk(node)
            )
        ]
        assert len(lookup_owners) == 1
        for reader in (review_envelope_nits.with_postable_nits, review_envelope_nits.review_comment_refusal):
            with self.subTest(reader=reader.__name__):
                calls = {
                    node.func.id
                    for node in ast.walk(ast.parse(inspect.getsource(reader)))
                    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                }
                assert lookup_owners[0] in calls
