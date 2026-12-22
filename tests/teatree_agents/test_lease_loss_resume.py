# test-path: cross-cutting — a lost lease recorded by the interruption home, continued through the runner entry point.
"""A run parked by a lost lease is continued by the next launch: same checkout, same conversation, one result."""

import shutil
import tempfile
from pathlib import Path
from typing import ClassVar
from unittest.mock import patch

from claude_agent_sdk import ClaudeAgentOptions
from django.test import TransactionTestCase

from teatree.agents import runner
from teatree.agents.harness_build_context import HarnessBuildContext
from teatree.agents.harness_registry import HarnessCapabilities, HarnessSpec
from teatree.agents.runner import HarnessOutcome, run_agent
from teatree.agents.runner_outcomes import Transport, outcome_failure
from teatree.agents.runner_usage import DispatchProvenance
from teatree.agents.skill_routing import clear_route_availability_cache
from teatree.config.agent_spawn import AgentRouteCandidate
from teatree.core.models import IssuedSession, Task, TaskAttempt
from teatree.types import SkillMetadata
from tests._routed_dispatch_kit import (
    PHASE,
    ROUTE_SKILL,
    ScriptedHarness,
    admit_route_fallback_loop,
    finished_run,
    install_skill_root,
    new_planned_task,
    register_fake_harness,
    route_entries,
    use_config_db,
)
from tests.factories import WorktreeFactory

HARNESS = "claude_like_6003"
ROUTE = (AgentRouteCandidate(HARNESS, "claude-opus-5-5"),)
INTERRUPTED_SESSION = "5b0f6c1e-3d2a-4f7b-9c8e-1a2b3c4d5e6f"
ENVELOPE_REPLY = '{"summary": "done"}'


# TransactionTestCase: run_agent samples usage on a worker thread that a TestCase transaction locks out
class TestTheLaunchAfterALostLease(TransactionTestCase):
    databases: ClassVar[set[str]] = {"default"}

    def setUp(self) -> None:
        self.opened: list[tuple[str | None, str | None]] = []
        clear_route_availability_cache()
        self.addCleanup(clear_route_availability_cache)
        register_fake_harness(
            self,
            HarnessSpec(
                name=HARNESS,
                factory=self._build,
                capabilities=HarnessCapabilities(hooks=True),
                allows_provider=False,
                unavailable_reason=lambda _context: None,
            ),
        )
        use_config_db(self, {ROUTE_SKILL: route_entries(ROUTE)})
        install_skill_root(self)
        admit_route_fallback_loop()
        self.task = new_planned_task()
        self.checkout = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.checkout, ignore_errors=True)
        WorktreeFactory(ticket=self.task.ticket, extra={"worktree_path": str(self.checkout)})
        self.task.claim(claimed_by="worker-A", lease_seconds=900)
        IssuedSession.objects.create(session_id=INTERRUPTED_SESSION, task=self.task)
        interrupted = HarnessOutcome(
            agent_text="Half of the change is written.",
            result_message=None,
            stuck_reason="lease lost for task: checkout occupancy moved on",
            lease_lost=True,
            session_id=INTERRUPTED_SESSION,
        )
        self.parked = outcome_failure(
            self.task,
            interrupted,
            phase=PHASE,
            lane=HARNESS,
            transport=Transport(provenance=DispatchProvenance(selected_harness=HARNESS)),
        )

    def _build(self, _context: HarnessBuildContext) -> ScriptedHarness:
        return ScriptedHarness(HarnessCapabilities(hooks=True), finished_run(ENVELOPE_REPLY), on_open=self._open)

    def _open(self, options: object) -> None:
        assert isinstance(options, ClaudeAgentOptions)
        self.opened.append((options.resume, str(options.cwd) if options.cwd else None))

    def _launch(self) -> TaskAttempt:
        self.task.refresh_from_db()
        with patch.object(runner, "verify_task_checkout"):
            attempt = run_agent(self.task, phase=PHASE, overlay_skill_metadata=SkillMetadata())
        self.task.refresh_from_db()
        return attempt

    def test_the_interrupted_run_is_parked_with_its_conversation(self) -> None:
        self.task.refresh_from_db()

        assert self.parked is not None
        assert self.parked.error.startswith("checkpoint_parked: lease lost")
        assert self.parked.agent_session_id == INTERRUPTED_SESSION
        assert (self.task.status, self.task.claimed_by) == (Task.Status.PENDING, "")

    def test_the_next_launch_continues_that_conversation_in_the_same_checkout(self) -> None:
        self._launch()

        assert self.opened == [(INTERRUPTED_SESSION, str(self.checkout))]

    def test_the_continued_run_leaves_exactly_one_result(self) -> None:
        attempt = self._launch()

        assert self.task.status == Task.Status.COMPLETED
        assert attempt.result["summary"] == "done"
        assert list(self.task.attempts.filter(exit_code=0, error="")) == [attempt]
        assert self.task.attempts.count() == 2
