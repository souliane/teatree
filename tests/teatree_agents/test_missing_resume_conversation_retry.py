"""A resume the CLI cannot find is retried once as a fresh conversation, never filed as a harness crash."""

from typing import ClassVar
from unittest.mock import patch

from claude_agent_sdk import ClaudeAgentOptions, ResultError
from django.test import TestCase, TransactionTestCase

from teatree.agents.harness_build_context import HarnessBuildContext
from teatree.agents.harness_registry import HarnessCapabilities, HarnessSpec
from teatree.agents.runner import _drive_with_heartbeat, run_agent
from teatree.agents.runner_failure_taxonomy import missing_conversation_reason
from teatree.agents.session_lineage import LINEAGE_HARNESS, resume_session_id
from teatree.agents.skill_routing import clear_route_availability_cache
from teatree.config.agent_spawn import AgentRouteCandidate
from teatree.core.modelkit.task_failure_taxonomy import FailureKind
from teatree.core.models import IssuedSession, Session, Task, TaskAttempt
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

HARNESS = "claude_like_758"
ROUTE = (AgentRouteCandidate(HARNESS, "claude-opus-5-5"),)
GONE_SESSION = "0a1c89a0-58d4-4c1e-9a43-2f7e1b6c9d10"
ENVELOPE_REPLY = '{"summary": "done"}'


def _cli_error(text: str) -> ResultError:
    return ResultError(
        f"Claude Code returned an error result: {text}",
        data={"subtype": "error_during_execution", "is_error": True, "errors": [text]},
        exit_code=1,
    )


MISSING_CONVERSATION = _cli_error(f"No conversation found with session ID: {GONE_SESSION}")
API_ERROR = _cli_error("API Error: 500 the model API answered 500")


# TransactionTestCase: run_agent samples usage on a worker thread that a TestCase transaction locks out
class TestAResumeWhoseConversationIsGone(TransactionTestCase):
    databases: ClassVar[set[str]] = {"default"}

    def setUp(self) -> None:
        self.opened_with: list[str | None] = []
        self.hook_counts: list[int] = []
        self.prompts: list[str] = []
        self.claims: list[tuple[str, str]] = []
        self.refusal: ResultError | None = MISSING_CONVERSATION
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
        self.task = _task_interrupted_in(GONE_SESSION)

    def _build(self, _context: HarnessBuildContext) -> ScriptedHarness:
        return ScriptedHarness(
            HarnessCapabilities(hooks=True), finished_run(ENVELOPE_REPLY), on_open=self._open, prompts=self.prompts
        )

    def _open(self, options: object) -> None:
        assert isinstance(options, ClaudeAgentOptions)
        resume = options.resume
        self.opened_with.append(resume)
        self.hook_counts.append(len((options.hooks or {}).get("PreToolUse", [])))
        self.claims.append((self.task.claimed_by, self.task.status))
        if resume and self.refusal is not None:
            raise self.refusal

    def _run(self) -> TaskAttempt:
        self.task.refresh_from_db()
        attempt = run_agent(self.task, phase=PHASE, overlay_skill_metadata=SkillMetadata())
        self.task.refresh_from_db()
        return attempt

    def test_the_same_claim_starts_a_fresh_conversation_without_recording_a_failure(self) -> None:
        attempt = self._run()

        assert self.opened_with == [GONE_SESSION, None]
        assert attempt.result["summary"] == "done"
        assert not attempt.error
        assert self.task.status == Task.Status.COMPLETED
        assert not self.task.attempts.filter(failure_kind=FailureKind.RESUME_REFUSED).exists()

    def test_each_drive_arms_its_own_hooks_with_the_same_brief_and_claim(self) -> None:
        self.task.claim(claimed_by="loop-slot")
        with patch("teatree.agents.runner._drive_with_heartbeat", wraps=_drive_with_heartbeat) as drive:
            self._run()

        first, fresh = self.hook_counts
        assert first > 0
        assert first == fresh
        resumed, restarted = drive.await_args_list
        assert resumed.args[1] == restarted.args[1]
        assert self.claims[0] == self.claims[1]
        assert self.claims[0][1] == Task.Status.CLAIMED
        assert len(self.prompts) == 1

    def test_another_error_at_session_start_keeps_its_harness_crash_kind(self) -> None:
        self.refusal = API_ERROR

        attempt = self._run()

        assert attempt.failure_kind == FailureKind.HARNESS_CRASH
        assert self.task.failure_kind == FailureKind.HARNESS_CRASH

    def test_the_next_message_of_a_chain_whose_conversation_is_gone_starts_fresh(self) -> None:
        earlier = _continuing(_task_interrupted_in(GONE_SESSION))
        self.task = earlier
        self._run()
        self.task = _continuing(earlier)

        self._run()

        assert self.opened_with == [GONE_SESSION, None, None]
        assert self.task.status == Task.Status.COMPLETED


class TestTheLineageOfAMissingConversation(TestCase):
    """The Claude SDK lineage, where ``Session.agent_id`` still names the conversation the CLI lost."""

    def setUp(self) -> None:
        self.parent = new_planned_task()
        self.parent.session.agent_id = GONE_SESSION
        self.parent.session.save(update_fields=["agent_id"])
        IssuedSession.objects.create(session_id=GONE_SESSION, task=self.parent)
        TaskAttempt.objects.create(
            task=self.parent, exit_code=1, selected_harness=LINEAGE_HARNESS, agent_session_id=GONE_SESSION
        )
        self.child = Task.objects.create(
            ticket=self.parent.ticket,
            session=self.parent.session,
            phase=PHASE,
            parent_task=self.parent,
            session_continuation=Task.SessionContinuation.PARENT,
        )

    def test_a_conversation_that_still_exists_is_handed_on(self) -> None:
        assert resume_session_id(self.child, harness=LINEAGE_HARNESS) == GONE_SESSION

    def test_a_later_task_is_not_handed_the_missing_conversation(self) -> None:
        TaskAttempt.objects.create(
            task=self.parent,
            exit_code=1,
            selected_harness=LINEAGE_HARNESS,
            error=missing_conversation_reason(GONE_SESSION),
        )

        assert resume_session_id(self.child, harness=LINEAGE_HARNESS) == ""
        assert resume_session_id(self.child) == ""

    def test_a_park_after_the_lost_resume_does_not_hand_the_conversation_back(self) -> None:
        _lost(self.child, GONE_SESSION)
        TaskAttempt.objects.create(
            task=self.child, exit_code=1, error="admission_held: no place", agent_session_id=GONE_SESSION
        )

        assert resume_session_id(self.child, harness=LINEAGE_HARNESS) == ""

    def test_a_retry_after_a_lost_resume_and_a_park_starts_fresh(self) -> None:
        _lost(self.child, GONE_SESSION)
        Task.objects.filter(pk=self.child.pk).update(status=Task.Status.PENDING)
        TaskAttempt.objects.record_admission_hold(int(self.child.pk), "no place")

        assert resume_session_id(self.child, harness=LINEAGE_HARNESS) == ""

    def test_a_newer_conversation_than_the_lost_one_is_still_resumed(self) -> None:
        _lost(self.parent, GONE_SESSION)
        IssuedSession.objects.create(session_id=LIVE_SESSION, task=self.parent)
        TaskAttempt.objects.create(
            task=self.parent, exit_code=1, selected_harness=LINEAGE_HARNESS, agent_session_id=LIVE_SESSION
        )

        assert resume_session_id(self.child, harness=LINEAGE_HARNESS) == LIVE_SESSION


LIVE_SESSION = "5b2d90b1-69e5-4f2a-8b54-3a8f2c7d0e21"


def _lost(task: Task, session_id: str) -> None:
    TaskAttempt.objects.create(
        task=task, exit_code=1, selected_harness=LINEAGE_HARNESS, error=missing_conversation_reason(session_id)
    )


def _continuing(parent: Task) -> Task:
    return Task.objects.create(
        ticket=parent.ticket,
        session=parent.session,
        phase=PHASE,
        parent_task=parent,
        session_continuation=Task.SessionContinuation.PARENT,
    )


def _task_interrupted_in(session_id: str) -> Task:
    """A task whose last attempt was killed mid-run in *session_id*, the CLI home that held it since recycled."""
    task = new_planned_task()
    Session.objects.filter(pk=task.session_id).update(agent_id=session_id)
    TaskAttempt.objects.create(
        task=task, exit_code=1, error="interrupted: SIGTERM", selected_harness=HARNESS, agent_session_id=session_id
    )
    Task.objects.filter(pk=task.pk).update(session_continuation=Task.SessionContinuation.SELF)
    task.refresh_from_db()
    return task
