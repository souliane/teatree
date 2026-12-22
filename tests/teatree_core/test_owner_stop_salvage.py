import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

from django.test import TestCase

from teatree.agents.attempt_recorder import AttemptUsage, record_result_envelope
from teatree.agents.prompt import build_task_prompt
from teatree.core.modelkit.task_failure_taxonomy import OWNER_STOP_REFUSAL_PREFIX
from teatree.core.models import DeferredQuestion, DeferredQuestionAudit, Task, Ticket, Worktree
from teatree.core.notify_question_drains import (
    drain_deferred_questions,
    drain_unmirrored_deferred_questions,
    reask_escalated_questions,
)
from teatree.loop.transient_requeue import requeue_transient_failed
from tests._git_forge_fixtures import GitForge
from tests._routed_dispatch_kit import admit_route_fallback_loop, new_planned_task
from tests.teatree_core.test_owner_stop_refusal import owner_stop

SIX_FACTS = ["One fact.", "Two facts.", "Three facts.", "Four facts.", "Five facts.", "Six facts."]
INTERNAL_QUESTION = "Should I run `t3 review checkout` before continuing?"
PASSING_RUN = {"name": "tests/test_example.py::test_example", "passed": True}
REVIEW = {"verdict": "merge_safe", "reviewed_sha": "c" * 40}
REVIEW_CONTEXT = {
    "work_item": "https://example.invalid/work_items/710",
    "documents": ["README.md"],
    "analysis": "Checked the behavior against the request and the documented contract.",
}


class TestARefusedStopKeepsARecordableResult(TestCase):
    def _claimed(self, phase: str, state: str) -> Task:
        task = new_planned_task()
        task.phase = phase
        task.save(update_fields=["phase"])
        Ticket.objects.filter(pk=task.ticket_id).update(state=state)
        task.ticket.refresh_from_db()
        task.claim(claimed_by="loop-slot")
        return task

    def _assert_withheld(self, task: Task) -> DeferredQuestion:
        row = DeferredQuestion.objects.get(parked_task=task)
        assert row.audience == DeferredQuestion.Audience.INTERNAL
        assert row.is_pending
        assert DeferredQuestionAudit.objects.filter(question=row, action="withheld").exists()
        assert not DeferredQuestion.owner_pending().exists()
        return row

    def test_a_passing_testing_result_survives_a_card_with_six_checked_facts(self) -> None:
        task = self._claimed("testing", Ticket.State.CODED)
        result = owner_stop(checked=SIX_FACTS) | {"tests_run": [PASSING_RUN]}

        attempt = record_result_envelope(task, result, phase="testing")

        task.refresh_from_db()
        task.ticket.refresh_from_db()
        assert attempt.error == ""
        assert task.status == Task.Status.COMPLETED
        assert task.ticket.state == Ticket.State.TESTED
        assert attempt.result == {"summary": result["summary"], "tests_run": [PASSING_RUN]}
        assert Task.objects.filter(parent_task=task, phase="reviewing", status=Task.Status.PENDING).exists()
        row = self._assert_withheld(task)
        assert "6 checked facts; give 1 to 4" in row.audits.get(action="withheld").note

    def test_a_recorded_review_verdict_survives_a_card_naming_an_internal_command(self) -> None:
        task = self._claimed("reviewing", Ticket.State.TESTED)
        result = owner_stop(INTERNAL_QUESTION) | {"review_verdict": REVIEW, "review_context": REVIEW_CONTEXT}

        attempt = record_result_envelope(task, result, phase="reviewing")

        task.refresh_from_db()
        task.ticket.refresh_from_db()
        assert attempt.error == ""
        assert task.status == Task.Status.COMPLETED
        assert task.ticket.state == Ticket.State.SELF_REVIEWED
        assert attempt.result == {
            "summary": result["summary"],
            "review_verdict": REVIEW,
            "review_context": REVIEW_CONTEXT,
        }
        assert not Task.objects.filter(parent_task=task, phase="shipping").exists()
        row = self._assert_withheld(task)
        assert row.question == INTERNAL_QUESTION
        assert "internal shorthand" in row.audits.get(action="withheld").note

    def test_committed_coding_work_still_survives_a_refused_card(self) -> None:
        task = self._claimed("coding", Ticket.State.WORK_STARTED)
        with TemporaryDirectory() as directory, TemporaryDirectory() as remote, patch.dict(os.environ):
            for name in tuple(os.environ):
                if name.startswith("GIT_"):
                    del os.environ[name]
            forge = GitForge(Path(directory))
            forge._git("config", "commit.gpgsign", "false")
            forge.commit({"app.py": "before\n"})
            forge.checkout("feature", new=True)
            forge.commit({"app.py": "after\n"})
            forge._git("init", "-q", "--bare", remote)
            forge._git("remote", "add", "origin", remote)
            forge._git("push", "-q", "origin", "feature")
            Worktree.objects.create(
                ticket=task.ticket, repo_path="example/repo", branch="feature", extra={"worktree_path": directory}
            )
            result = owner_stop(checked=SIX_FACTS) | {"files_modified": [{"path": "app.py", "action": "modified"}]}

            attempt = record_result_envelope(task, result, phase="coding")

        task.refresh_from_db()
        assert attempt.error == ""
        assert task.status == Task.Status.COMPLETED
        assert attempt.result["files_modified"] == result["files_modified"]
        assert "needs_user_input" not in attempt.result
        self._assert_withheld(task)
        assert Task.objects.filter(parent_task=task, phase="testing", status=Task.Status.PENDING).exists()

    def test_a_stop_without_testing_evidence_keeps_the_one_line_refusal_and_corrective_retry(self) -> None:
        admit_route_fallback_loop()
        task = self._claimed("testing", Ticket.State.CODED)

        attempt = record_result_envelope(task, owner_stop(checked=SIX_FACTS), phase="testing")

        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert attempt.error.startswith(OWNER_STOP_REFUSAL_PREFIX)
        assert "6 checked facts; give 1 to 4" in attempt.error
        assert len(attempt.error.splitlines()) == 1
        assert task.failure_reason == attempt.error
        assert not DeferredQuestion.objects.exists()
        assert requeue_transient_failed() == 1
        task.refresh_from_db()
        assert task.status == Task.Status.PENDING
        prompt = build_task_prompt(task)
        assert "Your owner question was refused" in prompt
        assert attempt.error in prompt
        assert "if only the owner can" in prompt

    def test_a_complete_valid_card_is_still_raised_to_the_owner(self) -> None:
        task = self._claimed("testing", Ticket.State.CODED)
        result = owner_stop()

        attempt = record_result_envelope(task, result, phase="testing")

        task.refresh_from_db()
        task.ticket.refresh_from_db()
        assert attempt.error == ""
        assert task.status == Task.Status.COMPLETED
        assert task.ticket.state == Ticket.State.CODED
        assert attempt.result == result
        row = DeferredQuestion.owner_pending().get(parked_task=task)
        assert row.question == result["user_input_reason"]
        assert not row.audits.filter(action="withheld").exists()
        assert not DeferredQuestion.internal_pending().exists()

    def test_no_owner_drain_posts_a_testing_card_that_was_parked(self) -> None:
        task = self._claimed("testing", Ticket.State.CODED)
        record_result_envelope(task, owner_stop(checked=SIX_FACTS) | {"tests_run": [PASSING_RUN]}, phase="testing")
        row = self._assert_withheld(task)
        backend = MagicMock()

        drain_unmirrored_deferred_questions(user_id="U0DEMOOWNER", backend=backend)
        drain_deferred_questions(user_id="U0DEMOOWNER", backend=backend)
        reask_escalated_questions(user_id="U0DEMOOWNER", backend=backend)

        backend.post_message.assert_not_called()
        row.refresh_from_db()
        assert row.audience == DeferredQuestion.Audience.INTERNAL
        assert row.is_pending

    def test_the_next_phase_is_told_which_stop_was_withheld_and_how_to_ask_again(self) -> None:
        task = self._claimed("testing", Ticket.State.CODED)
        result = owner_stop(checked=SIX_FACTS) | {"tests_run": [PASSING_RUN]}
        record_result_envelope(task, result, phase="testing")
        following = Task.objects.get(parent_task=task, phase="reviewing")

        prompt = build_task_prompt(following)

        assert "Your earlier stop for the owner was withheld (6 checked facts; give 1 to 4)" in prompt
        assert str(result["user_input_reason"]) in prompt
        assert "ask it again in plain words" in prompt
        assert "questions record" in prompt
        assert "was withheld" not in build_task_prompt(self._claimed("testing", Ticket.State.CODED))

    def test_a_toolless_result_is_not_salvaged_past_the_existing_action_check(self) -> None:
        task = self._claimed("coding", Ticket.State.WORK_STARTED)
        result = owner_stop(checked=SIX_FACTS) | {"files_modified": [{"path": "app.py", "action": "modified"}]}

        attempt = record_result_envelope(task, result, phase="coding", usage=AttemptUsage(tool_calls=0))

        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert attempt.error.startswith(OWNER_STOP_REFUSAL_PREFIX)
        assert attempt.result == result
        assert not DeferredQuestion.objects.exists()

    def test_a_malformed_review_verdict_is_still_refused_by_its_recorder(self) -> None:
        task = self._claimed("reviewing", Ticket.State.TESTED)
        result = owner_stop(INTERNAL_QUESTION) | {
            "review_verdict": REVIEW | {"findings": "not a list"},
            "review_context": REVIEW_CONTEXT,
        }

        attempt = record_result_envelope(task, result, phase="reviewing")

        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert "findings must be a list of objects" in attempt.error
        assert not DeferredQuestion.objects.exists()

    def test_a_refused_card_without_an_answer_still_fails_an_answering_phase(self) -> None:
        task = self._claimed("coordinating", Ticket.State.NOT_STARTED)

        attempt = record_result_envelope(task, owner_stop(checked=SIX_FACTS), phase="coordinating")

        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert attempt.error.startswith(OWNER_STOP_REFUSAL_PREFIX)
        assert not DeferredQuestion.objects.exists()

    def test_an_answer_is_still_delivered_when_its_card_is_refused(self) -> None:
        task = self._claimed("coordinating", Ticket.State.NOT_STARTED)
        result = owner_stop(checked=SIX_FACTS) | {
            "answer": {"text": "The requested checks passed.", "thread_ref": "1.2"}
        }

        with (
            patch("teatree.agents.reactive_envelope_recorders.post_owner_answer", return_value=True) as post,
            self.captureOnCommitCallbacks(execute=True),
        ):
            attempt = record_result_envelope(task, result, phase="coordinating")

        task.refresh_from_db()
        assert attempt.error == ""
        assert task.status == Task.Status.COMPLETED
        post.assert_called_once()
        assert "The requested checks passed." in post.call_args.args[1]
        assert "needs_user_input" not in attempt.result
        self._assert_withheld(task)

    def test_a_recordable_summary_uses_the_same_recheck_on_a_phase_without_required_evidence(self) -> None:
        task = self._claimed("scoping", Ticket.State.NOT_STARTED)

        attempt = record_result_envelope(task, owner_stop(checked=SIX_FACTS), phase="scoping")

        task.refresh_from_db()
        assert attempt.error == ""
        assert task.status == Task.Status.COMPLETED
        self._assert_withheld(task)
