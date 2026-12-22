"""A headless Claude dispatch resumes only the session its task is TYPED to continue.

Which conversation that is comes off ``Task.session_continuation``; the per-shape cases
are pinned lane-for-lane in ``test_session_continuation``. What this module adds is the
whole ``_build_options`` path — the resolved option the SDK actually receives — and the
honesty escalation, which is resolved separately from that choice: a fresh reviewing
session still routes to the most-honest model when a session earlier in its lineage
escalated.
"""

from claude_agent_sdk import ClaudeAgentOptions
from django.test import TestCase
from django.utils import timezone

from teatree.agent_sandbox.job_env import with_named_conversation
from teatree.agent_sandbox.placement import SESSION_SETTING
from teatree.agents._runner_options import SpawnOverrides, _build_options
from teatree.agents.harness_registry import HarnessCapabilities, starts_a_cli_child
from teatree.agents.prompt import build_system_context
from teatree.agents.runner import HarnessOutcome, _outcome_failure
from teatree.agents.session_lineage import honesty_subject, resume_or_issue, resume_session_id
from teatree.agents.usage_window import record_park
from teatree.core.models import HonestyEscalation, IssuedSession, Session, Task, TaskAttempt, Ticket
from teatree.core.models.task_handoff import schedule_resume
from tests._control_store import bound_control_store
from tests._distinct_tiers import DISTINCT_TIER_MODELS
from tests._routed_dispatch_kit import register_lane
from tests.factories import planned_ticket
from tests.teatree_agents._sdk_fake import result_message

_PLANNING_SESSION = "11111111-1111-4111-8111-111111111111"
_CODING_SESSION = "22222222-2222-4222-8222-222222222222"
_TESTING_SESSION = "33333333-3333-4333-8333-333333333333"
_REVIEWING_SESSION = "44444444-4444-4444-8444-444444444444"
_OTHER_THREAD = "01a1c8bc-bbec-7770-a65f-82afae84c778"
_OTHER_CHILD_THREAD = "01a1c8d0-5c2e-7770-a65f-82afae84c779"
_OTHER_LINEAGE_SESSION = "55555555-5555-4555-8555-555555555555"
_CLI_LANE = "another_cli_lane"
_SECOND_LANE = "second_like"
_UNKNOWN_LANE = "no_such_lane"


class _Lineage(TestCase):
    def setUp(self) -> None:
        self.ticket = planned_ticket()

    def _task(self, phase: str, *, parent: Task | None = None, **kwargs: object) -> Task:
        session = Session.objects.create(ticket=self.ticket, agent_id=phase)
        return Task.objects.create(ticket=self.ticket, session=session, phase=phase, parent_task=parent, **kwargs)

    def _ran(
        self,
        phase: str,
        agent_session_id: str,
        *,
        parent: Task | None = None,
        result: dict | None = None,
        status: str = Task.Status.PENDING,
    ) -> Task:
        task = self._task(phase, parent=parent, status=status)
        IssuedSession.objects.get_or_create(session_id=agent_session_id, defaults={"task": task})
        TaskAttempt.objects.create(task=task, agent_session_id=agent_session_id, result=result or {})
        return task

    @staticmethod
    def _resume(task: Task) -> str | None:
        return _build_options(task, "ctx", phase=task.phase, skills=[]).resume


class TestAnUntypedChildStartsAFreshClaudeSession(_Lineage):
    """The default shape — a child nobody typed as a continuation — never inherits a session."""

    def test_coding_after_planning_does_not_resume_the_planning_session(self) -> None:
        coding = self._task("coding", parent=self._ran("planning", _PLANNING_SESSION))

        assert self._resume(coding) is None

    def test_testing_after_coding_does_not_resume_the_coding_session(self) -> None:
        testing = self.ticket.schedule_testing(parent_task=self._ran("coding", _CODING_SESSION))

        assert self._resume(testing) is None

    def test_reviewing_after_testing_does_not_resume_the_testing_session(self) -> None:
        reviewing = self.ticket.schedule_review(parent_task=self._ran("testing", _TESTING_SESSION))

        assert self._resume(reviewing) is None

    def test_a_review_following_a_review_does_not_resume_the_earlier_review_session(self) -> None:
        reviewing = self._task("reviewing", parent=self._ran("reviewing", _REVIEWING_SESSION))

        assert self._resume(reviewing) is None

    def test_a_same_phase_child_of_a_same_phase_child_stays_fresh(self) -> None:
        coding = self._task("coding", parent=self._ran("planning", _PLANNING_SESSION))

        assert self._resume(self._task("coding", parent=coding)) is None


class TestATypedContinuationResumes(_Lineage):
    def test_the_needs_input_resume_continues_the_parked_session(self) -> None:
        parked = self._ran(
            "coding", _CODING_SESSION, result={"needs_user_input": True, "user_input_reason": "Which DB?"}
        )

        assert self._resume(schedule_resume(parked, answer="postgres-1")) == _CODING_SESSION

    def test_a_retry_reopened_in_place_continues_its_own_attempt_session(self) -> None:
        retry = self._ran("coding", _CODING_SESSION, parent=self._ran("coding", _PLANNING_SESSION))
        retry.session_continuation = Task.SessionContinuation.SELF
        retry.save(update_fields=["session_continuation"])

        assert self._resume(retry) == _CODING_SESSION


class TestOnlyASessionTheWorkerIssuedToTheLineageIsResumed(_Lineage):
    def test_a_run_that_reported_another_lineages_session_gets_a_fresh_one_and_never_mounts_the_other(self) -> None:
        elsewhere = self._ran("coding", _OTHER_LINEAGE_SESSION, status=Task.Status.COMPLETED)
        retry = self._task("coding", session_continuation=Task.SessionContinuation.SELF)
        TaskAttempt.objects.create(task=retry, agent_session_id=_OTHER_LINEAGE_SESSION)

        options = _build_options(retry, "ctx", phase="coding", skills=[])

        assert (options.resume, IssuedSession.objects.get(session_id=options.session_id).task) == (None, retry)
        assert with_named_conversation(options).env[SESSION_SETTING] == options.session_id
        assert IssuedSession.objects.get(session_id=_OTHER_LINEAGE_SESSION).task == elsewhere

    def test_a_retry_of_a_continuation_still_resumes_the_session_issued_to_its_parent(self) -> None:
        parent = self._ran("coding", _CODING_SESSION)
        retry = self._ran("coding", _CODING_SESSION, parent=parent)
        retry.session_continuation = Task.SessionContinuation.SELF
        retry.save(update_fields=["session_continuation"])

        options = _build_options(retry, "ctx", phase="coding", skills=[])

        assert (options.resume, options.session_id) == (_CODING_SESSION, None)
        assert with_named_conversation(options).env[SESSION_SETTING] == _CODING_SESSION


class TestALaneThatStartsACliChildResumesOnlyAnIssuedSession(_Lineage):
    def setUp(self) -> None:
        super().setUp()
        register_lane(self, _CLI_LANE, HarnessCapabilities(spawns_cli_child=True))

    def _retry_that_reported(self, session_id: str) -> Task:
        retry = self._task("coding", session_continuation=Task.SessionContinuation.SELF)
        TaskAttempt.objects.create(task=retry, agent_session_id=session_id, selected_harness=_CLI_LANE)
        return retry

    @staticmethod
    def _options(task: Task) -> ClaudeAgentOptions:
        return _build_options(task, "ctx", phase="coding", skills=[], overrides=SpawnOverrides(harness_name=_CLI_LANE))

    def test_a_session_its_run_reported_but_the_worker_never_issued_is_not_resumed_and_a_fresh_one_is_mounted(
        self,
    ) -> None:
        retry = self._retry_that_reported(_OTHER_LINEAGE_SESSION)

        options = self._options(retry)

        assert (options.resume, IssuedSession.objects.get(session_id=options.session_id).task) == (None, retry)
        assert with_named_conversation(options).env[SESSION_SETTING] == options.session_id

    def test_a_session_the_worker_issued_to_the_task_is_resumed(self) -> None:
        retry = self._retry_that_reported(_CODING_SESSION)
        IssuedSession.objects.create(session_id=_CODING_SESSION, task=retry)

        options = self._options(retry)

        assert (options.resume, options.session_id) == (_CODING_SESSION, None)


class TestALaneNoBackendCarriesIsTakenToStartACliChild(_Lineage):
    def test_it_resumes_only_an_issued_session_and_otherwise_starts_in_one_issued_now(self) -> None:
        retry = self._task("coding", session_continuation=Task.SessionContinuation.SELF)
        TaskAttempt.objects.create(task=retry, agent_session_id=_OTHER_LINEAGE_SESSION, selected_harness=_UNKNOWN_LANE)

        resume, issued = resume_or_issue(retry, harness=_UNKNOWN_LANE)
        IssuedSession.objects.create(session_id=_OTHER_LINEAGE_SESSION, task=retry)

        assert starts_a_cli_child(_UNKNOWN_LANE)
        assert (resume, IssuedSession.objects.get(session_id=issued).task) == (None, retry)
        assert resume_session_id(retry, harness=_UNKNOWN_LANE) == _OTHER_LINEAGE_SESSION


class TestAClaudeRetryNeverResumesAnotherHarnessConversation(_Lineage):
    """Another harness's thread id stored on the session row names no conversation the Claude CLI can resume."""

    def setUp(self) -> None:
        super().setUp()
        register_lane(self, _SECOND_LANE, HarnessCapabilities())

    def test_a_claude_retry_after_another_harness_attempt_starts_fresh(self) -> None:
        other_thread = "01a1c8bc-bbec-7770-a65f-82afae84c778"
        retry = self._task("coding", session_continuation=Task.SessionContinuation.SELF)
        Session.objects.filter(pk=retry.session_id).update(agent_id=other_thread)
        TaskAttempt.objects.create(task=retry, agent_session_id=other_thread, selected_harness=_SECOND_LANE)
        TaskAttempt.objects.create(task=retry, agent_session_id="", selected_harness="claude_sdk")
        retry.refresh_from_db()

        assert resume_session_id(retry, harness="claude_sdk") == ""

    def _other_parent_handing_off_to_a_child(self) -> Task:
        parent = self._task("coding")
        TaskAttempt.objects.create(
            task=parent,
            agent_session_id=_OTHER_THREAD,
            selected_harness=_SECOND_LANE,
            result={"needs_user_input": True, "user_input_reason": "Which DB?"},
        )
        return schedule_resume(parent, answer="postgres-1")

    @staticmethod
    def _requeue_in_place(task: Task) -> None:
        task.session_continuation = Task.SessionContinuation.SELF
        task.save(update_fields=["session_continuation"])

    def test_a_handoff_child_requeued_before_any_attempt_starts_fresh(self) -> None:
        child = self._other_parent_handing_off_to_a_child()
        self._requeue_in_place(child)

        assert resume_session_id(child, harness="claude_sdk") == ""

    def test_a_handoff_child_whose_own_run_began_a_new_thread_starts_fresh(self) -> None:
        child = self._other_parent_handing_off_to_a_child()
        TaskAttempt.objects.create(task=child, agent_session_id=_OTHER_CHILD_THREAD, selected_harness=_SECOND_LANE)
        self._requeue_in_place(child)

        assert resume_session_id(child, harness="claude_sdk") == ""

    def test_a_second_harness_dispatch_still_resumes_its_own_thread(self) -> None:
        retry = self._task("coding", session_continuation=Task.SessionContinuation.SELF)
        TaskAttempt.objects.create(task=retry, agent_session_id=_OTHER_THREAD, selected_harness=_SECOND_LANE)

        assert resume_session_id(retry, harness=_SECOND_LANE) == _OTHER_THREAD

    def test_a_claude_conversation_is_still_resumed_after_another_harness_attempt_of_another_task(self) -> None:
        TaskAttempt.objects.create(
            task=self._task("coding", status=Task.Status.COMPLETED),
            agent_session_id=_OTHER_THREAD,
            selected_harness=_SECOND_LANE,
        )
        retry = self._ran("coding", _CODING_SESSION)
        retry.session_continuation = Task.SessionContinuation.SELF
        retry.save(update_fields=["session_continuation"])

        assert resume_session_id(retry, harness="claude_sdk") == _CODING_SESSION


class TestTheHonestyEscalationFollowsTheLineage(_Lineage):
    def setUp(self) -> None:
        super().setUp()
        self.planning = self._ran("planning", _PLANNING_SESSION)
        self.testing = self._ran(
            "testing", _TESTING_SESSION, parent=self._ran("coding", _CODING_SESSION, parent=self.planning)
        )
        self.reviewing = self.ticket.schedule_review(parent_task=self.testing)
        bound_control_store(self).set_settings(
            {"agent_stage_models": {"reviewing": {"model": "balanced"}}, "agent_tier_models": DISTINCT_TIER_MODELS}
        )

    def _options(self):
        return _build_options(self.reviewing, "ctx", phase="reviewing", skills=[])

    def test_a_planning_escalation_raises_the_fresh_reviewing_session(self) -> None:
        HonestyEscalation.record(HonestyEscalation.Reason.USER_ASKED, session_id=_PLANNING_SESSION)

        options = self._options()

        assert options.model == DISTINCT_TIER_MODELS["frontier"]
        assert options.resume is None

    def test_a_sibling_task_scoped_escalation_does_not_bleed(self) -> None:
        sibling = self._task("reviewing", parent=self.testing)
        HonestyEscalation.record(HonestyEscalation.Reason.USER_ASKED, session_id=_PLANNING_SESSION, task_id=sibling.pk)

        assert self._options().model == DISTINCT_TIER_MODELS["balanced"]

    def test_a_task_scoped_planning_escalation_raises_its_reviewing_descendant(self) -> None:
        HonestyEscalation.record(
            HonestyEscalation.Reason.USER_ASKED, session_id=_PLANNING_SESSION, task_id=self.planning.pk
        )

        assert self._options().model == DISTINCT_TIER_MODELS["frontier"]

    def test_an_identically_scoped_sibling_lineage_does_not_raise_this_one(self) -> None:
        sibling_planning = self._ran("planning", _PLANNING_SESSION, status=Task.Status.COMPLETED)
        HonestyEscalation.record(
            HonestyEscalation.Reason.USER_ASKED, session_id=_PLANNING_SESSION, task_id=sibling_planning.pk
        )

        assert self._options().model == DISTINCT_TIER_MODELS["balanced"]


class TestTheHonestyLineageKeepsAnotherHarnessSessionAHandoffCopiedForward(_Lineage):
    def test_an_escalation_on_that_session_still_raises_the_reviewer(self) -> None:
        TaskAttempt.objects.create(
            task=self._task("coding", status=Task.Status.COMPLETED),
            agent_session_id=_OTHER_THREAD,
            selected_harness="second_like",
        )
        parent = self._task("coding")
        Session.objects.filter(pk=parent.session_id).update(agent_id=_OTHER_THREAD)
        TaskAttempt.objects.create(task=parent, agent_session_id=_OTHER_CHILD_THREAD, selected_harness="second_like")
        HonestyEscalation.record(HonestyEscalation.Reason.USER_ASKED, session_id=_OTHER_THREAD)

        reviewing = Task.objects.get(pk=self._task("reviewing", parent=parent).pk)

        assert honesty_subject(reviewing) is not None


class TestAFreshPhaseSessionReceivesTheParentResult(_Lineage):
    def test_coding_after_planning_reads_the_planning_result_from_its_prompt(self) -> None:
        planning = self._ran("planning", _PLANNING_SESSION, result={"summary": "split the resume walk by phase"})
        coding = self._task("coding", parent=planning)

        assert self._resume(coding) is None
        assert "split the resume walk by phase" in build_system_context(coding, skills=[])


class TestADeployCheckpointKeepsItsSessionThroughALaterPark(TestCase):
    """A park that ran nothing (a full lane, an admission refusal) sits between the checkpoint and the resume."""

    def test_the_claude_lane_still_resumes_the_checkpointed_session(self) -> None:
        ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR, issue_url="https://github.com/o/r/issues/420")
        session = Session.objects.create(ticket=ticket, agent_id="coding")
        task = Task.objects.create(ticket=ticket, session=session, phase="coding", status=Task.Status.PENDING)
        task.claim(claimed_by="worker-A", lease_seconds=900)
        IssuedSession.objects.create(session_id=_CODING_SESSION, task=task)
        checkpointed = HarnessOutcome(
            agent_text="half-way through the change",
            result_message=result_message(session_id=_CODING_SESSION, subtype="error_during_execution", is_error=True),
            stuck_reason="checkpoint: this worker is quiescing for a rolling deploy",
            checkpointed=True,
        )
        _outcome_failure(task, checkpointed, phase="coding")
        record_park(task, reason="limit_parked: every lane is exhausted", not_before=timezone.now())
        task.refresh_from_db()

        assert resume_session_id(task, harness="claude_sdk") == _CODING_SESSION
