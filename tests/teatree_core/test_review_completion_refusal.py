"""A review that recorded no verdict is an unrecordable review, not a harness crash that is queued again."""

from pathlib import Path
from tempfile import TemporaryDirectory
from typing import ClassVar
from unittest.mock import patch

import pytest
from django.test import TransactionTestCase

from teatree.agents import attempt_recorder as attempt_recorder_mod
from teatree.core import agent_admission
from teatree.core.admission.measured_admission import Decision
from teatree.core.modelkit.task_failure_taxonomy import REVIEW_UNRECORDABLE_PREFIX, FailureKind
from teatree.core.models import AutoReviewDispatch, ReviewVerdict, Task, TaskAttempt
from teatree.core.models.errors import InvalidTransitionError
from teatree.core.models.review_verdict import ReviewEvidenceGap
from teatree.core.tasks import execute_task
from teatree.loop.transient_requeue import requeue_transient_failed
from tests._fake_claude_cli_kit import harness_spawning, installed_fake_claude_cli
from tests._machine_probe import pinned_capacity_inputs
from tests._routed_dispatch_kit import OVERLAY, admit_dispatch_loop, install_skill_root, use_config_db

PHASE = "reviewing"
SLUG = "example-group/tooling/example-factory"
PR_ID = 791
PR_URL = f"https://gitlab.com/{SLUG}/-/merge_requests/{PR_ID}"
HEAD = "1f4b9c2ad0e7f61c83b25d90ac174e5f60a1b2c3"
HEALTHY_HOST = Decision(1, "headroom", 1, hold=False, inputs=pinned_capacity_inputs())
GUARD_SENTENCE = "review task cannot complete without a recorded review outcome"

_PROSE_ONLY_CLI = r"""
import json
import sys


def emit(message):
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


PROSE = "Review prose without an envelope."
for raw in sys.stdin:
    message = json.loads(raw)
    if message["type"] == "control_request":
        reply = {"subtype": "success", "request_id": message["request_id"], "response": {}}
        emit({"type": "control_response", "response": reply})
    elif message["type"] == "user":
        block = {"type": "text", "text": PROSE}
        emit({"type": "assistant", "session_id": "s", "message": {"role": "assistant", "model": "m", "content": [block]}})
        emit({"type": "result", "subtype": "success", "duration_ms": 1, "duration_api_ms": 1, "is_error": False,
              "num_turns": 1, "session_id": "s", "total_cost_usd": 0.0, "usage": {}, "result": PROSE})
"""


# TransactionTestCase: execute_task samples usage on a worker thread that a TestCase transaction locks out
class TestAReviewThatRecordedNoVerdict(TransactionTestCase):
    databases: ClassVar[set[str]] = {"default"}

    def setUp(self) -> None:
        use_config_db(self, {})
        install_skill_root(self)
        admit_dispatch_loop()
        self.enterContext(patch.object(agent_admission, "read_capacity", return_value=HEALTHY_HOST))
        dispatch = AutoReviewDispatch.enqueue(slug=SLUG, pr_id=PR_ID, head_sha=HEAD, pr_url=PR_URL, overlay=OVERLAY)
        assert dispatch is not None
        assert dispatch.task is not None
        self.task = dispatch.task

    def execute(self) -> None:
        cli = self.enterContext(
            installed_fake_claude_cli(Path(self.enterContext(TemporaryDirectory())), _PROSE_ONLY_CLI)
        )
        self.enterContext(harness_spawning(cli))
        # no clone: the run must not fetch the merge request into a real checkout
        self.enterContext(patch("teatree.core.worktree.clone_paths.matching_clone", return_value=None))
        execute_task.func(self.task.pk, PHASE)

    def test_is_unrecordable_with_the_guards_sentence_and_is_not_retried(self) -> None:
        with patch.object(attempt_recorder_mod, "record_unrecorded_review_outcome", return_value=None):
            self.execute()

        self.task.refresh_from_db()
        attempt = TaskAttempt.objects.get(task=self.task)
        assert self.task.status == Task.Status.FAILED
        assert attempt.error == f"{REVIEW_UNRECORDABLE_PREFIX}{GUARD_SENTENCE}"
        assert attempt.failure_kind == FailureKind.REVIEW_UNRECORDABLE
        assert not ReviewVerdict.objects.exists()

        assert requeue_transient_failed() == 0
        self.task.refresh_from_db()
        assert self.task.status == Task.Status.FAILED
        assert not Task.objects.filter(ticket=self.task.ticket, status=Task.Status.PENDING).exists()

    def test_still_completes_when_the_run_records_its_unverified_outcome(self) -> None:
        self.execute()

        self.task.refresh_from_db()
        assert self.task.status == Task.Status.COMPLETED
        recorded = ReviewVerdict.objects.get()
        assert recorded.reviewed_sha == HEAD
        assert recorded.verdict == ReviewVerdict.Verdict.UNVERIFIED
        assert recorded.evidence_gaps == [ReviewEvidenceGap.REVIEW_UNRECORDED]

    def test_a_transition_refusal_that_is_not_the_guards_is_still_a_requeued_harness_crash(self) -> None:
        with (
            patch.object(Task, "complete", side_effect=InvalidTransitionError(GUARD_SENTENCE)),
            pytest.raises(InvalidTransitionError),
        ):
            self.execute()

        attempt = TaskAttempt.objects.get(task=self.task)
        assert attempt.failure_kind == FailureKind.HARNESS_CRASH
        assert not attempt.error.startswith(REVIEW_UNRECORDABLE_PREFIX)

        assert requeue_transient_failed() == 1
        self.task.refresh_from_db()
        assert self.task.status == Task.Status.PENDING
