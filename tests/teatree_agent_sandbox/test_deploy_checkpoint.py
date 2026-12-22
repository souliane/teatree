import json
import os
import subprocess
from datetime import timedelta
from pathlib import Path

import pytest
from claude_agent_sdk import ClaudeAgentOptions
from django.test import TestCase
from django.utils import timezone

from teatree.agent_sandbox import dispatch
from teatree.agent_sandbox.bridge import BRIDGE_DIR_SETTING
from teatree.agent_sandbox.bridge_client import RUN_TOKEN_SETTING
from teatree.agents.attempt_recorder import AttemptUsage
from teatree.agents.runner_interruption import _record_checkpoint
from teatree.core.modelkit.task_failure_taxonomy import classify_failure
from teatree.core.models import Session, Task, TaskAttempt, Ticket, WorkerGeneration, Worktree
from teatree.core.models.task_repair_queries import phase_attempts
from teatree.core.worktree.checkout_fence import claim_task_checkout_or_park
from teatree.generation import GENERATION_ENV
from teatree.ops.models import RunGrantDelivery
from tests._agent_sandbox_bridge_kit import running_bridge
from tests._control_plane import enter_control_plane

SHA_N = "1" * 40
SHA_NEXT = "2" * 40
SESSION_ID = "0f1e2d3c-4b5a-4968-8776-655443322110"


class TestDeployCheckpoint(TestCase):
    @pytest.fixture(autouse=True)
    def _environment(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        self.environment = monkeypatch
        self.root = tmp_path

    def _claimed_task(self) -> Task:
        ticket = Ticket.objects.create(overlay="t3-teatree")
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")
        self.environment.setenv(GENERATION_ENV, SHA_N)
        WorkerGeneration.objects.boot(SHA_N)
        task.claim(claimed_by="worker-N", claimed_by_session="run-N", lease_seconds=900)
        return task

    def _park_and_take_over(self, task: Task) -> TaskAttempt:
        predecessor = WorkerGeneration.objects.get(sha=SHA_N)
        predecessor.begin_drain(deadline=timezone.now() + timedelta(minutes=10))
        attempt = _record_checkpoint(
            task,
            checkpoint="checkpoint: this worker is quiescing for a rolling deploy",
            usage=AttemptUsage(agent_session_id=SESSION_ID, input_tokens=900, output_tokens=300),
        )
        WorkerGeneration.objects.register(SHA_NEXT)
        WorkerGeneration.objects.hand_over(SHA_NEXT)
        self.environment.setenv(GENERATION_ENV, SHA_NEXT)
        return attempt

    def test_a_deploy_checkpoint_is_immediately_claimable_without_spending_a_work_iteration(self) -> None:
        task = self._claimed_task()
        checkout = self.root / "checkout"
        checkout.mkdir()
        git_env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        for arguments in (
            ("init", "--initial-branch=feature"),
            (
                "-c",
                "user.name=test",
                "-c",
                "user.email=test@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "--allow-empty",
                "-m",
                "seed",
            ),
        ):
            subprocess.run(["git", "-C", str(checkout), *arguments], check=True, capture_output=True, env=git_env)
        (checkout / "unfinished.py").write_text("print('work in progress')\n", encoding="utf-8")
        Worktree.objects.create(
            ticket=task.ticket,
            overlay="t3-teatree",
            repo_path="example-factory",
            branch="feature",
            extra={"worktree_path": str(checkout)},
        )
        TaskAttempt.objects.create(task=task, ended_at=timezone.now(), exit_code=1, error="result_error: retry")
        before = [attempt.pk for attempt in phase_attempts(task)]
        reclaims = task.reclaim_count

        checkpoint = self._park_and_take_over(task)
        task.refresh_from_db()
        successor = WorkerGeneration.objects.get(sha=SHA_NEXT)

        assert checkpoint.error.startswith("checkpoint_parked: ")
        assert not checkpoint.error.startswith("limit_parked:")
        assert checkpoint.failure_kind == "checkpoint_interrupted"
        assert checkpoint.outcome == TaskAttempt.Outcome.PARKED
        assert checkpoint.iteration == 0
        assert [attempt.pk for attempt in phase_attempts(task)] == before
        assert task.not_before is not None
        assert successor.activated_at is not None
        assert task.not_before <= successor.activated_at
        task.claim(claimed_by="worker-N+1", claimed_by_session="run-N+1", lease_seconds=900)
        assert claim_task_checkout_or_park(task) is None
        task.refresh_from_db()
        assert task.pk == checkpoint.task_id
        assert task.claimed_generation == SHA_NEXT
        assert task.reclaim_count == reclaims
        assert task.session_continuation == Task.SessionContinuation.SELF
        assert not task.attempts.filter(error__startswith="checkout_parked:").exists()
        assert (checkout / "unfinished.py").read_text(encoding="utf-8") == "print('work in progress')\n"
        task.complete(result_artifact_path="resumed-result.json")
        task.refresh_from_db()
        assert task.status == Task.Status.COMPLETED
        assert task.reclaim_count == reclaims

    def test_checkpoint_classification_cannot_be_hidden_by_a_quoted_usage_limit(self) -> None:
        reason = "checkpoint_parked: deploy interrupted; prior tool output said rate_limit: token outage"

        assert classify_failure(reason) == "checkpoint_interrupted"

    @pytest.mark.integration
    def test_a_resumed_run_gets_its_first_real_bridge_request_accepted(self) -> None:
        task = self._claimed_task()
        self._park_and_take_over(task)
        task.claim(claimed_by="worker-N+1", claimed_by_session="run-N+1", lease_seconds=900)

        with (
            running_bridge(generation=SHA_N) as predecessor,
            running_bridge(generation=SHA_NEXT, directory=predecessor.root.parents[1]) as bridge,
        ):
            enter_control_plane(self.environment)
            self.environment.setenv(BRIDGE_DIR_SETTING, str(bridge.root.parents[1]))
            self.environment.setenv(dispatch.RUNS_DIR_SETTING, str(bridge.root / "runs"))
            self.environment.setenv("FACTORY_AGENT_WORKSPACES_ROOT", str(bridge.cwd.parent))
            with dispatch.sandbox_run(task):
                options = dispatch.sandboxed_options(ClaudeAgentOptions(cwd=str(bridge.cwd)))
                token = options.env.get(RUN_TOKEN_SETTING)
                assert token
                assert bridge.grants.lookup(token).task_id == task.pk
                response = bridge.client(None, "mcp", env=options.env)
                assert response.returncode == 0, response.stderr
                assert json.loads(response.stdout)["argv"] == [
                    "mcp",
                    "serve",
                    "--withhold-write",
                    "slack_delete",
                    "--withhold-write",
                    "slack_edit",
                    "--withhold-write",
                    "slack_unreact",
                ]
                predecessor.server.stop()
                after_retirement = bridge.client(None, "mcp", env=options.env)
                assert after_retirement.returncode == 0, after_retirement.stderr
            assert bridge.grants.lookup(token) is None

        delivery = RunGrantDelivery.objects.get(task=task)
        assert delivery.outcome == RunGrantDelivery.Outcome.DELIVERED
        assert task.claimed_generation == SHA_NEXT
