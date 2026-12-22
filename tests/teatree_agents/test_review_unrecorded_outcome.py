"""A verdict-review task records an explicit head-bound unverified attempt."""

import asyncio
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast
from unittest.mock import patch

import pytest
from claude_agent_sdk import ClaudeAgentOptions, ResultMessage
from django.test import TestCase

import teatree.agents.runner as runner_mod
from teatree.agents.attempt_recorder import record_result_envelope
from teatree.agents.review_unrecorded_outcome import record_unrecorded_review_outcome
from teatree.agents.runner import HarnessOutcome, run_agent
from teatree.cli.doctor.checks_reconciliation import _check_review_dispatch_saturation
from teatree.core.merge.authorization import assert_review_verdict_gate
from teatree.core.merge.errors import MergePreconditionError
from teatree.core.modelkit.task_failure_taxonomy import FailureKind
from teatree.core.models import (
    AutoReviewDispatch,
    PullRequest,
    ReviewVerdict,
    SelfPrReviewClaim,
    Session,
    Task,
    TaskAttempt,
    Ticket,
)
from teatree.core.models.per_head_claim import MAX_DISPATCH_ATTEMPTS
from teatree.core.models.review_target import REVIEW_RETRY_HEAD_KEY
from teatree.core.models.review_verdict import HeadVerdictState
from tests._git_repo import make_git_repo, run_git

_SLUG = "souliane/teatree"
_PR_ID = 5782
_HEAD = "1f4b9c2ad0e7f61c83b25d90ac174e5f60a1b2c3"


def _task(*, phase: str = "reviewing", head: str = _HEAD) -> Task:
    ticket = Ticket.objects.create(
        issue_url=f"https://github.com/{_SLUG}/pull/{_PR_ID}",
        overlay="teatree",
        role=Ticket.Role.REVIEWER,
        extra={"reviewed_sha": head},
    )
    session = Session.objects.create(ticket=ticket, agent_id="cold-reviewer")
    task = Task.objects.create(ticket=ticket, session=session, phase=phase, status=Task.Status.PENDING)
    task.claim(claimed_by="headless-reviewer")
    return task


def _envelope(*, head: str = _HEAD) -> dict[str, object]:
    return {
        "summary": "Reviewed the pull request at its dispatched head.",
        "review_context": {
            "work_item": f"https://github.com/{_SLUG}/pull/{_PR_ID}",
            "documents": ["BLUEPRINT.md"],
            "analysis": "Compared the change with its acceptance criteria.",
        },
        "review_verdict": {
            "verdict": "merge_safe",
            "reviewed_sha": head,
            "reviewer_identity": "cold-reviewer-5782",
            "gh_verify_result": "green",
            "findings": [],
        },
    }


def _prose_only_outcome() -> HarnessOutcome:
    return HarnessOutcome(
        agent_text="Review prose without an envelope.",
        result_message=ResultMessage(
            subtype="success", duration_ms=10, duration_api_ms=8, is_error=False, num_turns=1, session_id="s1"
        ),
        stuck_reason=None,
        tool_calls=1,
    )


class ReviewUnrecordedOutcomeTest(TestCase):
    def test_wrong_head_retry_rearms_auto_review_dispatch(self) -> None:
        retry_head = "b" * 40
        task = _task()
        dispatch = AutoReviewDispatch.objects.create(
            slug=_SLUG,
            pr_id=_PR_ID,
            head_sha=_HEAD,
            pr_url=f"https://github.com/{_SLUG}/pull/{_PR_ID}",
            task=task,
        )
        task.ticket.merge_extra(merge_into_dicts={REVIEW_RETRY_HEAD_KEY: {str(task.pk): retry_head}})
        task.ticket.refresh_from_db()

        attempt = record_result_envelope(task, {"summary": "No result."}, phase="reviewing", envelope_parsed=False)

        dispatch.refresh_from_db()
        assert attempt.error == ""
        assert attempt.result["review_verdict"]["reviewed_sha"] == retry_head
        assert dispatch.state == AutoReviewDispatch.State.UNVERIFIED

    def test_review_checkout_setup_error_records_a_failed_attempt(self) -> None:
        task = _task()
        with (
            patch.object(runner_mod, "staged_skills_or_refusal", return_value=([], [])),
            patch.object(runner_mod, "provisioned_review_checkout", side_effect=OSError("checkout root unavailable")),
        ):
            attempt = run_agent(task, phase="reviewing", overlay_skill_metadata={})

        assert attempt.error == "review checkout provisioning failed: checkout root unavailable"
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED

    def test_pre_pr_prose_self_review_keeps_the_no_envelope_retry(self) -> None:
        ticket = Ticket.objects.create(issue_url="https://github.com/example/repo/issues/7", role=Ticket.Role.AUTHOR)
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="reviewing")
        task.claim(claimed_by="headless-reviewer")

        attempt = record_result_envelope(
            task, {"summary": "Review prose only."}, phase="reviewing", envelope_parsed=False
        )

        assert attempt.error.startswith("no_result_envelope:")
        assert not attempt.error.startswith("review_unrecordable:")
        assert not ReviewVerdict.objects.exists()

    def test_issue_anchored_author_pr_without_attempt_head_keeps_bounded_retry(self) -> None:
        ticket = Ticket.objects.create(issue_url=f"https://github.com/{_SLUG}/issues/7", role=Ticket.Role.AUTHOR)
        PullRequest.objects.create(
            ticket=ticket,
            url=f"https://github.com/{_SLUG}/pull/{_PR_ID}",
            repo=_SLUG,
            iid=str(_PR_ID),
        )
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="reviewing")
        task.claim(claimed_by="headless-reviewer")

        attempt = record_result_envelope(
            task, {"summary": "Review prose only."}, phase="reviewing", envelope_parsed=False
        )

        assert attempt.error.startswith("no_result_envelope:")
        assert not ReviewVerdict.objects.exists()

    def test_issue_anchored_author_pr_prose_binds_to_the_attempted_head(self) -> None:
        ticket = Ticket.objects.create(
            issue_url=f"https://github.com/{_SLUG}/issues/7",
            role=Ticket.Role.AUTHOR,
            extra={"reviewed_sha": _HEAD},
        )
        PullRequest.objects.create(
            ticket=ticket,
            url=f"https://github.com/{_SLUG}/pull/{_PR_ID}",
            repo=_SLUG,
            iid=str(_PR_ID),
        )
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="reviewing")
        task.claim(claimed_by="headless-reviewer")

        real_run = asyncio.run

        def run_and_move(awaitable: object) -> HarnessOutcome:
            outcome = real_run(awaitable)
            ticket.merge_extra(set_keys={"reviewed_sha": "b" * 40})
            return outcome

        with (
            patch("teatree.core.worktree.clone_paths.matching_clone", return_value=None),
            patch.object(runner_mod, "_drive_with_heartbeat", return_value=_prose_only_outcome()),
            patch.object(runner_mod.asyncio, "run", side_effect=run_and_move),
            patch.object(runner_mod, "staged_skills_or_refusal", return_value=([], [])),
        ):
            attempt = run_agent(task, phase="reviewing", overlay_skill_metadata={})

        task.refresh_from_db()
        assert attempt.error == ""
        assert task.status == Task.Status.COMPLETED
        assert attempt.result["review_verdict"]["reviewed_sha"] == _HEAD
        assert ReviewVerdict.objects.get(slug=_SLUG, pr_id=_PR_ID).reviewed_sha == _HEAD

    def test_ticket_head_change_during_run_does_not_rebind_unverified_attempt(self) -> None:
        task = _task()

        real_run = asyncio.run

        def run_and_move(awaitable: object) -> HarnessOutcome:
            outcome = real_run(awaitable)
            task.ticket.merge_extra(set_keys={"reviewed_sha": "b" * 40})
            return outcome

        with (
            patch("teatree.core.worktree.clone_paths.matching_clone", return_value=None),
            patch.object(runner_mod, "_drive_with_heartbeat", return_value=_prose_only_outcome()),
            patch.object(runner_mod.asyncio, "run", side_effect=run_and_move),
            patch.object(runner_mod, "staged_skills_or_refusal", return_value=([], [])),
        ):
            attempt = run_agent(task, phase="reviewing", overlay_skill_metadata={})

        assert attempt.error == ""
        assert attempt.result["review_verdict"]["reviewed_sha"] == _HEAD
        assert ReviewVerdict.objects.get(slug=_SLUG, pr_id=_PR_ID).reviewed_sha == _HEAD

    def test_wrong_head_retry_rearms_the_dispatched_claim(self) -> None:
        retry_head = "b" * 40
        marker = SelfPrReviewClaim.claim(slug=_SLUG, pr_id=_PR_ID, head_sha=_HEAD)
        assert marker is not None
        task = _task()
        task.ticket.merge_extra(merge_into_dicts={REVIEW_RETRY_HEAD_KEY: {str(task.pk): retry_head}})
        task.ticket.refresh_from_db()

        attempt = record_result_envelope(task, {"summary": "No result."}, phase="reviewing", envelope_parsed=False)

        marker.refresh_from_db()
        assert attempt.error == ""
        assert attempt.result["review_verdict"]["reviewed_sha"] == retry_head
        assert marker.state == SelfPrReviewClaim.State.UNVERIFIED
        assert SelfPrReviewClaim.claim(slug=_SLUG, pr_id=_PR_ID, head_sha=_HEAD) is not None

    def test_runner_snapshot_keeps_the_original_wrong_head_claim(self) -> None:
        marker = SelfPrReviewClaim.claim(slug=_SLUG, pr_id=_PR_ID, head_sha=_HEAD)
        assert marker is not None
        task = _task()
        retry_head = "b" * 40
        task.ticket.merge_extra(merge_into_dicts={REVIEW_RETRY_HEAD_KEY: {str(task.pk): retry_head}})
        task.ticket.refresh_from_db()

        with (
            patch("teatree.core.worktree.clone_paths.matching_clone", return_value=None),
            patch.object(runner_mod, "_drive_with_heartbeat", return_value=_prose_only_outcome()),
            patch.object(runner_mod, "staged_skills_or_refusal", return_value=([], [])),
        ):
            attempt = run_agent(task, phase="reviewing", overlay_skill_metadata={})

        marker.refresh_from_db()
        assert attempt.error == ""
        assert attempt.result["review_verdict"]["reviewed_sha"] == retry_head
        assert marker.state == SelfPrReviewClaim.State.UNVERIFIED

    def test_recorded_unverified_verdict_keeps_its_returned_findings(self) -> None:
        task = _task()
        ReviewVerdict.record(
            slug=_SLUG,
            pr_id=_PR_ID,
            reviewed_sha=_HEAD,
            verdict="unverified",
            reviewer_identity="cold-reviewer-5782",
            evidence_gaps=["ci_unreadable"],
            gh_verify_result="pending",
            ticket=task.ticket,
        )
        result = _envelope()
        result["review_verdict"] = {
            "verdict": "unverified",
            "reviewed_sha": _HEAD,
            "reviewer_identity": "cold-reviewer-5782",
            "gh_verify_result": "pending",
            "evidence_gaps": ["ci_unreadable"],
            "findings": [
                {"severity": "low", "summary": "CI could not be read.", "file": "", "line": 0, "kind": "note"}
            ],
        }

        attempt = record_result_envelope(task, result, phase="reviewing")

        assert attempt.error == ""
        assert attempt.result["review_verdict"] == result["review_verdict"]
        assert "returned_review_verdict" not in attempt.result

    def test_non_review_task_does_not_record_a_verdict(self) -> None:
        task = _task(phase="coding")

        record_unrecorded_review_outcome(task, phase="coding")

        assert not ReviewVerdict.objects.exists()

    def test_owner_stop_does_not_record_a_verdict(self) -> None:
        task = _task()
        TaskAttempt.objects.create(
            task=task,
            result={"needs_user_input": True, "user_input_reason": "Which head should I review?"},
            error="",
        )

        record_unrecorded_review_outcome(task, phase="reviewing")

        assert not ReviewVerdict.objects.exists()

    def test_review_without_recorded_outcome_completes_unverified_and_rearms(self) -> None:
        marker = SelfPrReviewClaim.claim(slug=_SLUG, pr_id=_PR_ID, head_sha=_HEAD)
        assert marker is not None
        task = _task()

        attempt = record_result_envelope(
            task, {"summary": "The run ended without a result."}, phase="reviewing", envelope_parsed=False
        )

        task.refresh_from_db()
        marker.refresh_from_db()
        assert attempt.error == ""
        assert attempt.exit_code == 0
        assert attempt.result["review_verdict"]["verdict"] == "unverified"
        assert attempt.result["review_verdict"]["reviewed_sha"] == _HEAD
        assert attempt.result["review_verdict"]["evidence_gaps"] == ["review_unrecorded"]
        assert task.status == Task.Status.COMPLETED
        assert marker.state == SelfPrReviewClaim.State.UNVERIFIED
        verdict = ReviewVerdict.objects.get(slug=_SLUG, pr_id=_PR_ID, reviewed_sha=_HEAD)
        assert verdict.verdict == ReviewVerdict.Verdict.UNVERIFIED
        assert verdict.evidence_gaps == ["review_unrecorded"]
        state = ReviewVerdict.objects.effective_state_at(slug=_SLUG, pr_id=_PR_ID, head_sha=_HEAD)
        assert state is HeadVerdictState.NO_MERGE_SAFE
        with pytest.raises(MergePreconditionError):
            assert_review_verdict_gate(slug=_SLUG, pr_id=_PR_ID, head_sha=_HEAD)
        assert SelfPrReviewClaim.claim(slug=_SLUG, pr_id=_PR_ID, head_sha=_HEAD) is not None
        marker.refresh_from_db()
        assert marker.attempts == 2

    def test_existing_recorded_verdict_does_not_gain_an_unverified_row(self) -> None:
        task = _task(phase="reviewing")
        ReviewVerdict.record(
            slug=_SLUG,
            pr_id=_PR_ID,
            reviewed_sha=_HEAD,
            verdict="merge_safe",
            reviewer_identity="cold-reviewer-5782",
            ticket=task.ticket,
        )

        attempt = record_result_envelope(task, _envelope(), phase="reviewing")

        task.refresh_from_db()
        assert attempt.error == ""
        assert task.status == Task.Status.COMPLETED
        assert not ReviewVerdict.objects.filter(verdict="unverified").exists()

    def test_repeated_unverified_attempts_rearm_until_the_claim_is_saturated(self) -> None:
        marker = SelfPrReviewClaim.claim(slug=_SLUG, pr_id=_PR_ID, head_sha=_HEAD)
        assert marker is not None
        first = _task(phase="reviewing")

        for attempt_number in range(1, MAX_DISPATCH_ATTEMPTS + 1):
            task = first
            if attempt_number > 1:
                session = Session.objects.create(ticket=first.ticket, agent_id="cold-reviewer")
                task = Task.objects.create(
                    ticket=first.ticket,
                    session=session,
                    phase="reviewing",
                    status=Task.Status.PENDING,
                )
                task.claim(claimed_by="headless-reviewer")
            attempt = record_result_envelope(
                task,
                {"summary": "The run ended without a result."},
                phase="reviewing",
                envelope_parsed=False,
            )
            marker.refresh_from_db()
            assert attempt.error == ""
            assert marker.state == SelfPrReviewClaim.State.UNVERIFIED
            assert marker.attempts == attempt_number
            if attempt_number < MAX_DISPATCH_ATTEMPTS:
                assert SelfPrReviewClaim.claim(slug=_SLUG, pr_id=_PR_ID, head_sha=_HEAD) is not None

        assert ReviewVerdict.objects.filter(slug=_SLUG, pr_id=_PR_ID, reviewed_sha=_HEAD).count() == 1
        assert SelfPrReviewClaim.saturated().filter(pk=marker.pk).exists()
        finding = _check_review_dispatch_saturation()
        assert finding.is_alarm
        assert "review_unrecorded" in finding.message

    def test_unbindable_review_fails_with_named_reason(self) -> None:
        task = _task(head="")

        attempt = record_result_envelope(task, _envelope(), phase="reviewing")

        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert attempt.error.startswith("review_unrecordable:")
        assert attempt.failure_kind == FailureKind.REVIEW_UNRECORDABLE
        assert not ReviewVerdict.objects.exists()

    def test_malformed_review_head_fails_with_named_reason(self) -> None:
        task = _task(head="short")

        attempt = record_result_envelope(
            task, {"summary": "The run stopped without a verdict.", "needs_user_input": True}, phase="reviewing"
        )

        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert attempt.error.startswith("review_unrecordable:")
        assert not ReviewVerdict.objects.exists()

    def _assert_prose_only_review_records_unverified(self, phase: str, *, prior_context: bool = False) -> None:
        task = _task(phase=phase)
        if prior_context:
            task.ticket.record_review_context(
                f"https://github.com/{_SLUG}/pull/{_PR_ID}", ["BLUEPRINT.md"], "Prior review context."
            )

        def drive(*_args: object, **_kwargs: object) -> HarnessOutcome:
            return HarnessOutcome(
                agent_text="The run ended before it could return a review result.",
                result_message=ResultMessage(
                    subtype="success", duration_ms=10, duration_api_ms=8, is_error=False, num_turns=1, session_id="s1"
                ),
                stuck_reason=None,
                tool_calls=1,
            )

        with (
            patch("teatree.core.worktree.clone_paths.matching_clone", return_value=None),
            patch.object(runner_mod, "_drive_with_heartbeat", side_effect=drive),
            patch.object(runner_mod, "staged_skills_or_refusal", return_value=([], [])),
        ):
            attempt = run_agent(task, phase=phase, overlay_skill_metadata={})

        task.refresh_from_db()
        assert attempt.error == ""
        assert task.status == Task.Status.COMPLETED
        task.ticket.refresh_from_db()
        assert task.ticket.state != Ticket.State.REVIEW_DELIVERED
        assert attempt.result["review_verdict"]["verdict"] == "unverified"
        assert "returned_review_verdict" not in attempt.result
        assert ReviewVerdict.objects.get(slug=_SLUG, pr_id=_PR_ID).evidence_gaps == ["review_unrecorded"]

    def test_prose_only_review_records_unverified(self) -> None:
        marker = SelfPrReviewClaim.claim(slug=_SLUG, pr_id=_PR_ID, head_sha=_HEAD)
        assert marker is not None
        self._assert_prose_only_review_records_unverified("reviewing")
        marker.refresh_from_db()
        assert marker.state == SelfPrReviewClaim.State.UNVERIFIED

    def test_prose_only_reviewing_records_unverified(self) -> None:
        self._assert_prose_only_review_records_unverified("reviewing")

    def test_prose_only_reviewing_with_prior_context_remains_undelivered(self) -> None:
        self._assert_prose_only_review_records_unverified("reviewing", prior_context=True)

    def test_prose_only_e2e_reviewing_records_unverified(self) -> None:
        self._assert_prose_only_review_records_unverified("e2e_reviewing")

    def test_runner_checks_out_the_head_without_moving_the_runtime_clone(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            origin = make_git_repo(root / "origin.git", bare=True)
            seed = make_git_repo(root / "seed")
            run_git(seed, "remote", "add", "origin", str(origin))
            run_git(seed, "push", "-q", "origin", "main")
            volume = make_git_repo(root / "volume", initial_commit=False)
            run_git(volume, "remote", "add", "origin", str(origin))
            run_git(volume, "fetch", "-q", "origin", "main")
            run_git(volume, "checkout", "-q", "-B", "main", "FETCH_HEAD")
            (seed / "review.txt").write_text("review head\n")
            run_git(seed, "add", "review.txt")
            run_git(seed, "commit", "-q", "-m", "review head")
            head = run_git(seed, "rev-parse", "HEAD")
            run_git(seed, "push", "-q", "origin", f"HEAD:refs/pull/{_PR_ID}/head")
            task = _task(phase="e2e_reviewing", head=head)
            before = (
                run_git(volume, "rev-parse", "HEAD"),
                run_git(volume, "symbolic-ref", "--short", "HEAD"),
                (volume / ".git" / "logs" / "HEAD").read_bytes(),
            )

            def drive(*_args: object, **_kwargs: object) -> HarnessOutcome:
                options = cast("ClaudeAgentOptions", _args[2])
                assert options.cwd is not None
                assert Path(options.cwd).resolve() != volume.resolve()
                assert run_git(Path(options.cwd), "rev-parse", "HEAD") == head
                run_git(Path(options.cwd), "checkout", "-q", "--detach", "HEAD~1")
                return HarnessOutcome(
                    agent_text=json.dumps(_envelope(head=head)),
                    result_message=ResultMessage(
                        subtype="success",
                        duration_ms=10,
                        duration_api_ms=8,
                        is_error=False,
                        num_turns=1,
                        session_id="s1",
                    ),
                    stuck_reason=None,
                    tool_calls=1,
                )

            with (
                patch.dict(os.environ, {"FACTORY_DISPOSABLE_CHECKOUT_ROOTS": str(root)}),
                patch("teatree.core.worktree.clone_paths.matching_clone", return_value=volume),
                patch.object(runner_mod, "_drive_with_heartbeat", side_effect=drive),
            ):
                attempt = run_agent(task, phase="e2e_reviewing", overlay_skill_metadata={})

            after = (
                run_git(volume, "rev-parse", "HEAD"),
                run_git(volume, "symbolic-ref", "--short", "HEAD"),
                (volume / ".git" / "logs" / "HEAD").read_bytes(),
            )
            assert after == before
            assert attempt.error == ""
