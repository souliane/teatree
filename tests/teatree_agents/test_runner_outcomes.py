"""How a finished drive is recorded when the model that served it is not the one it asked for."""

import json

from claude_agent_sdk import AssistantMessage, SystemMessage, ToolResultBlock, ToolUseBlock
from django.test import TestCase

from teatree.agents.credential_policy import PLANS_ONLY_MARKER, plans_only
from teatree.agents.runner import run_agent
from teatree.agents.runner_outcomes import Transport, _failure_usage, record_round_handoff, record_success
from teatree.agents.runner_stream import HarnessOutcome
from teatree.agents.runner_usage import DispatchProvenance
from teatree.core.modelkit.conversation_end import exhausted_the_conversation
from teatree.core.modelkit.task_failure_taxonomy import FailureKind
from teatree.core.models import AnthropicTokenUsage, IssuedSession, Session, Task, TaskAttempt
from tests.factories import planned_ticket
from tests.teatree_agents._sdk_fake import assistant_text, assistant_tool_use, cli_api_error, fake_sdk, result_message

_ENVELOPE = {"summary": "Done", "files_modified": [{"path": "src/x.py", "action": "modified"}]}
_PARKED_SESSION = "33333333-3333-4333-8333-333333333333"
_OTHER_SESSION = "44444444-4444-4444-8444-444444444444"
_ACTION_UNVERIFIED = "action_unverified: "

_SERVED_BY_SONNET = {
    "claude-haiku-4-5-20251001": {"inputTokens": 900, "outputTokens": 40, "contextWindow": 200_000},
    "claude-sonnet-5": {"inputTokens": 20, "cacheReadInputTokens": 400_000, "contextWindow": 1_000_000},
}


def _fallback(content: str) -> SystemMessage:
    return SystemMessage(
        subtype="model_fallback",
        data={
            "type": "system",
            "subtype": "model_fallback",
            "original_model": "claude-opus-5-5",
            "fallback_model": "claude-sonnet-5",
            "content": content,
        },
    )


_CLI_TOO_OLD = _fallback(
    "Switched to Sonnet 5 because claude-opus-5-5 returned an error that could not be retried (400 "
    '{"type":"error","error":{"details":{"error_code":"claude_code_version_too_old"}}})'
)
_OVERLOADED = _fallback("Switched to Sonnet 5 because claude-opus-5-5 is overloaded (529)")


class _Drive(TestCase):
    def setUp(self) -> None:
        self.ticket = planned_ticket()
        self.task = Task.objects.create(ticket=self.ticket, session=Session.objects.create(ticket=self.ticket))

    def _drive(self, stream: list[object]) -> TaskAttempt:
        with fake_sdk(stream):
            attempt = run_agent(self.task, phase="coding", overlay_skill_metadata={})
        self.task.refresh_from_db()
        return attempt

    def _successful_stream(self, *head: object) -> list[object]:
        return [
            *head,
            assistant_tool_use(),
            assistant_text(json.dumps(_ENVELOPE)),
            result_message(model_usage=_SERVED_BY_SONNET, num_turns=4),
        ]


class TestRoundHandoffPreservesCredentialRetry(_Drive):
    def test_existing_round_note_does_not_erase_plans_only_retry(self) -> None:
        self.task.claim(claimed_by="test")
        self.task.execution_reason = f"Start\n[round-ceiling-continuation] Old round\n{PLANS_ONLY_MARKER}"
        self.task.save(update_fields=["execution_reason"])
        outcome = HarnessOutcome(
            agent_text="Progress", result_message=None, stuck_reason=None, round_handoff="50 turns"
        )

        record_round_handoff(self.task, outcome, usage=_failure_usage(outcome, lane="", transport=Transport()))

        self.task.refresh_from_db()
        assert plans_only(self.task)
        assert "Fresh round" in self.task.execution_reason


class TestADowngradeForcedByAnOutdatedCliFailsLoud(_Drive):
    def test_a_run_that_reported_success_is_recorded_failed_under_its_own_kind(self) -> None:
        attempt = self._drive(self._successful_stream(_CLI_TOO_OLD))

        assert attempt.exit_code == 1
        assert attempt.failure_kind == FailureKind.CLI_TOO_OLD_FOR_MODEL
        assert self.task.status == Task.Status.FAILED
        assert self.task.attempts.count() == 1

    def test_the_attempt_names_the_model_that_actually_served_it(self) -> None:
        attempt = self._drive(self._successful_stream(_CLI_TOO_OLD))

        assert attempt.model == "claude-sonnet-5"
        assert attempt.model_fell_back

    def test_a_run_parked_on_a_limit_after_the_fallback_is_requeued_fresh(self) -> None:
        """Parked on a usage window, then resumed as Opus 5.5 into a Sonnet-grown conversation."""
        limit = result_message(
            subtype="error_during_execution",
            is_error=True,
            result="Claude usage limit reached for this session.",
            session_id=_PARKED_SESSION,
            num_turns=162,
        )

        self._drive([_CLI_TOO_OLD, assistant_text("working"), cli_api_error(str(limit.result)), limit])

        assert self.task.status == Task.Status.PENDING
        assert self.task.session_continuation == Task.SessionContinuation.FRESH

    def test_a_capacity_fallback_still_completes(self) -> None:
        attempt = self._drive(self._successful_stream(_OVERLOADED))

        assert attempt.exit_code == 0
        assert self.task.status == Task.Status.COMPLETED
        assert attempt.model == "claude-sonnet-5"

    def test_a_genuine_failure_keeps_its_own_name(self) -> None:
        attempt = self._drive([_CLI_TOO_OLD, result_message(is_error=True, result="boom", num_turns=2)])

        assert attempt.failure_kind == FailureKind.RESULT_ERROR
        assert self.task.attempts.count() == 1


class TestAResumeTheCliDeclinedStartsTheRetryFresh(_Drive):
    """A declined resume was filed ``no_result_envelope`` and resumed into the same wall."""

    _DECLINED = result_message(num_turns=0, result="", session_id=_PARKED_SESSION)

    def _park_a_conversation(self) -> None:
        IssuedSession.objects.create(session_id=_PARKED_SESSION, task=self.task)
        TaskAttempt.objects.create(task=self.task, agent_session_id=_PARKED_SESSION, exit_code=1, num_turns=40)
        Task.objects.filter(pk=self.task.pk).update(session_continuation=Task.SessionContinuation.SELF)
        self.task.refresh_from_db()

    def test_a_declined_resume_is_an_exhausted_conversation(self) -> None:
        self._park_a_conversation()

        attempt = self._drive([self._DECLINED])

        assert exhausted_the_conversation(attempt.error)

    def test_its_retry_does_not_resume_the_same_conversation(self) -> None:
        self._park_a_conversation()
        self._drive([self._DECLINED])

        self.task.reopen()

        assert self.task.session_continuation == Task.SessionContinuation.FRESH

    def test_a_fresh_run_that_took_no_turn_keeps_its_own_refusal(self) -> None:
        attempt = self._drive([self._DECLINED])

        assert attempt.error.startswith(_ACTION_UNVERIFIED)


def test_failure_usage_keeps_requested_loads_bare_and_once() -> None:
    receipt = {
        "requested": ["code"],
        "found": ["code"],
        "injected": [],
        "explicit_load": ["code"],
        "missing": [],
        "evidence": [],
        "observed_loads": [],
        "status": "unverified",
    }
    outcome = HarnessOutcome(
        agent_text="",
        result_message=None,
        stuck_reason=None,
        observed_skill_loads=("code", "code", "other", "t3:code"),
    )
    transport = Transport(provenance=DispatchProvenance(skill_assurance=receipt))

    usage = _failure_usage(outcome, lane="", transport=transport)

    assert usage.skill_assurance is not None
    assert usage.skill_assurance["observed_loads"] == ["code"]


def test_failure_usage_without_a_receipt_stays_without_one() -> None:
    outcome = HarnessOutcome(agent_text="", result_message=None, stuck_reason=None, observed_skill_loads=("code",))

    assert _failure_usage(outcome, lane="", transport=Transport()).skill_assurance is None


class TestSkillLoadsAcrossAttempts(_Drive):
    def _completed(self, session_id: str) -> TaskAttempt:
        return self._drive(
            [
                assistant_tool_use(),
                assistant_text(json.dumps(_ENVELOPE)),
                result_message(session_id=session_id, num_turns=4),
            ]
        )

    def _previous(
        self, *, session_id: str = _PARKED_SESSION, task: Task | None = None, loads: list[str] | None = None
    ) -> None:
        owner = task or self.task
        if session_id:
            IssuedSession.objects.get_or_create(session_id=session_id, defaults={"task": owner})
        TaskAttempt.objects.create(
            task=owner,
            agent_session_id=session_id,
            exit_code=1,
            num_turns=3,
            result={"skill_assurance": {"observed_loads": ["code"] if loads is None else loads}},
        )

    def test_a_parked_run_records_skill_loads(self) -> None:
        skills = ("t3:code", "t3:code", "t3:review")
        skill_call = AssistantMessage(
            content=[
                ToolUseBlock(id=f"skill{i}", name="Skill", input={"skill": skill}) for i, skill in enumerate(skills)
            ],
            model="",
        )
        skill_result = AssistantMessage(
            content=[ToolResultBlock(tool_use_id=f"skill{i}", content="loaded") for i in range(len(skills))],
            model="",
        )
        limit = result_message(
            subtype="error_during_execution",
            is_error=True,
            result="Claude usage limit reached for this session.",
            session_id=_PARKED_SESSION,
            num_turns=3,
        )

        attempt = self._drive([skill_call, skill_result, cli_api_error(str(limit.result)), limit])

        assert attempt.failure_kind == FailureKind.USAGE_LIMIT_PARKED
        assert attempt.result["skill_assurance"]["observed_loads"] == ["code"]

    def test_a_resumed_run_inherits_its_sessions_loads(self) -> None:
        self._previous()
        Task.objects.filter(pk=self.task.pk).update(session_continuation=Task.SessionContinuation.SELF)
        self.task.refresh_from_db()

        attempt = self._completed(_PARKED_SESSION)

        assert attempt.result["skill_assurance"]["observed_loads"] == ["code"]

    def test_a_resumed_run_skips_missing_and_non_text_prior_loads(self) -> None:
        TaskAttempt.objects.create(task=self.task, agent_session_id=_PARKED_SESSION, result={})
        self._previous(loads=["code"])
        TaskAttempt.objects.create(
            task=self.task,
            agent_session_id=_PARKED_SESSION,
            result={"skill_assurance": {"observed_loads": [42]}},
        )
        Task.objects.filter(pk=self.task.pk).update(session_continuation=Task.SessionContinuation.SELF)
        self.task.refresh_from_db()

        attempt = self._completed(_PARKED_SESSION)

        assert attempt.result["skill_assurance"]["observed_loads"] == ["code"]

    def test_a_different_session_does_not_inherit_loads(self) -> None:
        self._previous()
        Task.objects.filter(pk=self.task.pk).update(session_continuation=Task.SessionContinuation.SELF)
        self.task.refresh_from_db()

        attempt = self._completed(_OTHER_SESSION)

        assert attempt.result["skill_assurance"]["observed_loads"] == []

    def test_a_fresh_run_does_not_inherit_loads(self) -> None:
        self._previous()

        attempt = self._completed(_PARKED_SESSION)

        assert attempt.result["skill_assurance"]["observed_loads"] == []

    def test_an_empty_session_does_not_inherit_loads(self) -> None:
        self._previous(session_id="")
        assert self.task.attempts.skill_loads_in_session("") == []
        Task.objects.filter(pk=self.task.pk).update(session_continuation=Task.SessionContinuation.SELF)
        self.task.refresh_from_db()

        attempt = self._completed("")

        assert attempt.result["skill_assurance"]["observed_loads"] == []

    def test_another_tasks_loads_do_not_count(self) -> None:
        other_task = Task.objects.create(ticket=self.ticket, session=Session.objects.create(ticket=self.ticket))
        self._previous(loads=[])
        self._previous(task=other_task)
        Task.objects.filter(pk=self.task.pk).update(session_continuation=Task.SessionContinuation.SELF)
        self.task.refresh_from_db()

        attempt = self._completed(_PARKED_SESSION)

        assert attempt.result["skill_assurance"]["observed_loads"] == []

    def _child_of(self, parent: Task, *, continuation: str = Task.SessionContinuation.PARENT) -> Task:
        child = Task.objects.create(
            ticket=self.ticket, session=Session.objects.create(ticket=self.ticket), parent_task=parent, phase="coding"
        )
        Task.objects.filter(pk=child.pk).update(session_continuation=continuation)
        child.refresh_from_db()
        return child

    def test_a_run_resuming_its_parents_session_inherits_the_parents_loads(self) -> None:
        self._previous()
        self.task = self._child_of(self.task)

        attempt = self._completed(_PARKED_SESSION)

        assert attempt.result["skill_assurance"]["observed_loads"] == ["code"]

    def test_a_requeued_child_inherits_the_loads_of_both_its_parent_and_its_own_earlier_run(self) -> None:
        self._previous()
        child = self._child_of(self.task, continuation=Task.SessionContinuation.SELF)
        self._previous(task=child, loads=["architecture-design"])
        self.task = child

        attempt = self._completed(_PARKED_SESSION)

        assert sorted(attempt.result["skill_assurance"]["observed_loads"]) == ["architecture-design", "code"]

    def test_a_siblings_loads_do_not_count(self) -> None:
        self._previous()
        self._previous(task=self._child_of(self.task), loads=["architecture-design"])
        self.task = self._child_of(self.task)

        attempt = self._completed(_PARKED_SESSION)

        assert attempt.result["skill_assurance"]["observed_loads"] == ["code"]


class TestAMeteredSuccessRecordsItsSigningKeyAsFunded(_Drive):
    _KEY = "anthropic/key-a/api-key"

    def _succeed(self, *, lane: str, account: str) -> None:
        outcome = HarnessOutcome(
            agent_text=json.dumps({"summary": "done"}), result_message=result_message(), stuck_reason=None
        )
        transport = Transport(account=account, metered=lane == TaskAttempt.Lane.METERED)
        record_success(self.task, outcome, phase="retro", lane=lane, transport=transport)

    def test_the_key_that_signed_reads_funded_afterwards(self) -> None:
        self._succeed(lane=TaskAttempt.Lane.METERED, account=self._KEY)

        row = AnthropicTokenUsage.objects.get(pass_path=self._KEY)
        assert row.is_fresh()
        assert not row.is_exhausted

    def test_a_subscription_success_or_an_unrouted_key_records_no_reading(self) -> None:
        self._succeed(lane=TaskAttempt.Lane.SUBSCRIPTION, account="anthropic/a/oauth")
        self._succeed(lane=TaskAttempt.Lane.METERED, account="")

        assert not AnthropicTokenUsage.objects.exists()


class TestARolledOverRunRecordsItsHandOver(_Drive):
    def _record(self, *, rolled_over: bool) -> TaskAttempt:
        outcome = HarnessOutcome(
            agent_text=json.dumps({"summary": "done"}),
            result_message=result_message(),
            stuck_reason=None,
            rolled_over=rolled_over,
        )
        return record_success(self.task, outcome, phase="retro")

    def test_the_attempt_says_it_rolled_over_and_its_conversation_is_not_continued(self) -> None:
        attempt = self._record(rolled_over=True)

        assert attempt.result["rolled_over"] is True
        assert attempt.cannot_continue_its_conversation()

    def test_an_ordinary_end_says_nothing_of_a_rollover_and_its_conversation_goes_on(self) -> None:
        attempt = self._record(rolled_over=False)

        assert "rolled_over" not in attempt.result
        assert not attempt.cannot_continue_its_conversation()
