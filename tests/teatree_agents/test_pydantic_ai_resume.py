"""Durable pydantic_ai conversation persistence — park/resume parity."""

import asyncio
from collections.abc import AsyncIterator
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.test import TestCase, TransactionTestCase
from django.utils import timezone
from pydantic_ai import Agent
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import ModelMessage, ModelMessagesTypeAdapter
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.models.test import TestModel

import teatree.agents.harness as harness_mod
from teatree.agents.pydantic_ai_resume import (
    UnreadableConversationCheckpointError,
    persist_parked_thread,
    rehydrate_thread_for_resume,
    release_finished_thread,
    retain_run_thread,
)
from teatree.agents.runner import HarnessOutcome, _outcome_failure, run_agent
from teatree.agents.runner_heartbeat import _kept_closing_connection
from teatree.core.models import ConfigSetting, Session, SessionCommand, Task, TaskAttempt, Ticket
from teatree.core.models.task_handoff import schedule_resume
from tests.factories import planned_ticket


def _run(prompt: str, *, output: str) -> list[ModelMessage]:
    agent = Agent(TestModel(custom_output_text=output))
    return asyncio.run(agent.run(prompt)).all_messages()


class TestPersistParkedThread(TestCase):
    def setUp(self) -> None:
        self.ticket = Ticket.objects.create()
        self.session = Session.objects.create(ticket=self.ticket)
        self.task = Task.objects.create(ticket=self.ticket, session=self.session)

    def test_stores_the_serialized_history_keyed_by_task_pk(self) -> None:
        history = _run("hello", output="hi")

        persist_parked_thread(self.task, history)

        self.ticket.refresh_from_db()
        stored = self.ticket.extra["pydantic_ai_threads"][str(self.task.pk)]
        assert ModelMessagesTypeAdapter.validate_python(stored) == history

    def test_does_not_clobber_an_unrelated_extra_key(self) -> None:
        self.ticket.merge_extra(set_keys={"tests_passed": True})

        persist_parked_thread(self.task, _run("hello", output="hi"))

        self.ticket.refresh_from_db()
        assert self.ticket.extra["tests_passed"] is True
        assert str(self.task.pk) in self.ticket.extra["pydantic_ai_threads"]

    def test_two_parked_tasks_on_the_same_ticket_both_persist(self) -> None:
        other = Task.objects.create(ticket=self.ticket, session=self.session)

        persist_parked_thread(self.task, _run("first", output="a"))
        persist_parked_thread(other, _run("second", output="b"))

        self.ticket.refresh_from_db()
        threads = self.ticket.extra["pydantic_ai_threads"]
        assert str(self.task.pk) in threads
        assert str(other.pk) in threads

    def test_a_long_held_ticket_keeps_a_sibling_thread_stored_meanwhile(self) -> None:
        held = Task.objects.select_related("ticket").get(pk=self.task.pk)
        sibling = Task.objects.create(ticket=self.ticket, session=self.session)
        persist_parked_thread(sibling, _run("sibling", output="b"))

        persist_parked_thread(held, _run("held", output="a"))

        self.ticket.refresh_from_db()
        assert set(self.ticket.extra["pydantic_ai_threads"]) == {str(held.pk), str(sibling.pk)}

    def test_a_resume_from_a_long_held_ticket_keeps_a_sibling_thread_stored_meanwhile(self) -> None:
        persist_parked_thread(self.task, _run("held", output="a"))
        Task.objects.filter(pk=self.task.pk).update(session_continuation=Task.SessionContinuation.SELF)
        held = Task.objects.select_related("ticket").get(pk=self.task.pk)
        sibling = Task.objects.create(ticket=self.ticket, session=self.session)
        persist_parked_thread(sibling, _run("sibling", output="b"))

        assert rehydrate_thread_for_resume(held) is not None

        self.ticket.refresh_from_db()
        assert set(self.ticket.extra["pydantic_ai_threads"]) == {str(held.pk), str(sibling.pk)}


class TestTheRunThreadLifecycle(TestCase):
    """A run's conversation is kept for whatever continues it, and dropped once nothing will."""

    def setUp(self) -> None:
        self.ticket = Ticket.objects.create()
        self.session = Session.objects.create(ticket=self.ticket)
        self.task = Task.objects.create(ticket=self.ticket, session=self.session)
        self.task.claim(claimed_by="worker", lease_seconds=300)
        self.history = _run("hello", output="hi")

    def _finished(self, status: str, result: dict[str, object]) -> None:
        retain_run_thread(self.task, self.history)
        TaskAttempt.objects.create(task=self.task, result=result)
        Task.objects.filter(pk=self.task.pk).update(status=status)
        release_finished_thread(self.task)

    def _stored(self) -> bool:
        self.ticket.refresh_from_db()
        return str(self.task.pk) in self.ticket.extra.get("pydantic_ai_threads", {})

    def test_a_finished_run_retains_its_conversation_under_its_own_pk(self) -> None:
        retain_run_thread(self.task, self.history)

        self.ticket.refresh_from_db()
        stored = self.ticket.extra["pydantic_ai_threads"][str(self.task.pk)]
        assert ModelMessagesTypeAdapter.validate_python(stored) == self.history

    def test_a_late_exit_cannot_replace_the_new_claims_conversation(self) -> None:
        Task.objects.filter(pk=self.task.pk).update(lease_expires_at=timezone.now())
        successor = Task.objects.get(pk=self.task.pk)
        successor.claim(claimed_by="worker", lease_seconds=300)
        newer = _run("continue", output="new checkpoint")
        retain_run_thread(successor, newer)
        retain_run_thread(self.task, self.history)
        self.ticket.refresh_from_db()
        stored = self.ticket.extra["pydantic_ai_threads"][str(self.task.pk)]
        assert ModelMessagesTypeAdapter.validate_python(stored) == newer

    def test_a_late_exit_cannot_discard_the_conversation_waiting_for_an_answer(self) -> None:
        self._finished(Task.Status.COMPLETED, {"needs_user_input": True})
        late = HarnessOutcome(agent_text="", result_message=None, stuck_reason="lease lost", lease_lost=True)
        _outcome_failure(self.task, late, phase=self.task.phase)
        release_finished_thread(self.task)
        assert self._stored()

    def test_a_transport_with_no_conversation_retains_nothing(self) -> None:
        retain_run_thread(self.task, None)

        self.ticket.refresh_from_db()
        assert "pydantic_ai_threads" not in self.ticket.extra

    def test_a_completed_run_that_did_not_ask_releases_its_conversation(self) -> None:
        self._finished(Task.Status.COMPLETED, {"summary": "done"})

        assert not self._stored()

    def test_a_run_that_asked_for_input_keeps_its_conversation_for_the_answer(self) -> None:
        self._finished(Task.Status.COMPLETED, {"summary": "blocked", "needs_user_input": True})

        assert self._stored()

    def test_a_failed_run_keeps_its_conversation_for_the_retry(self) -> None:
        self._finished(Task.Status.FAILED, {})

        assert self._stored()

    def test_a_limit_parked_row_resumes_its_own_conversation(self) -> None:
        retain_run_thread(self.task, self.history)
        self.task.park(not_before=timezone.now() + timedelta(hours=1))

        resumed = rehydrate_thread_for_resume(self.task)

        assert resumed is not None
        assert resumed.history == self.history
        assert resumed.ancestor == self.task


class TestRehydrateThreadForResume(TestCase):
    """The store mechanics of a resume, once the continuation lineage has selected its source."""

    def setUp(self) -> None:
        self.ticket = Ticket.objects.create()
        self.session = Session.objects.create(ticket=self.ticket)
        self.parked = Task.objects.create(ticket=self.ticket, session=self.session)

    def _continuing(self, parent: Task) -> Task:
        return Task.objects.create(
            ticket=self.ticket,
            session=self.session,
            parent_task=parent,
            session_continuation=Task.SessionContinuation.PARENT,
        )

    def test_no_parent_task_returns_none(self) -> None:
        assert rehydrate_thread_for_resume(self.parked) is None

    def test_immediate_parent_thread_is_rehydrated(self) -> None:
        history = _run("hello", output="hi")
        persist_parked_thread(self.parked, history)
        resumed = self._continuing(self.parked)

        result = rehydrate_thread_for_resume(resumed)

        assert result is not None
        assert result.history == history
        assert result.ancestor == self.parked

    def test_rehydration_keeps_the_entry(self) -> None:
        history = _run("hello", output="hi")
        persist_parked_thread(self.parked, history)
        resumed = self._continuing(self.parked)

        rehydrate_thread_for_resume(resumed)

        self.ticket.refresh_from_db()
        assert str(self.parked.pk) in self.ticket.extra["pydantic_ai_threads"]

    def test_walks_multiple_parent_hops_to_find_the_thread(self) -> None:
        history = _run("hello", output="hi")
        persist_parked_thread(self.parked, history)
        resumed = self._continuing(self._continuing(self.parked))

        result = rehydrate_thread_for_resume(resumed)

        assert result is not None
        assert result.history == history
        assert result.ancestor == self.parked

    def test_no_thread_anywhere_in_the_chain_returns_none(self) -> None:
        resumed = self._continuing(self.parked)
        assert rehydrate_thread_for_resume(resumed) is None

    def test_malformed_stored_thread_refuses_to_load(self) -> None:
        self.ticket.merge_extra(set_keys={"pydantic_ai_threads": {str(self.parked.pk): [{"not": "a message"}]}})
        resumed = self._continuing(self.parked)

        with pytest.raises(UnreadableConversationCheckpointError):
            rehydrate_thread_for_resume(resumed)
        assert self.ticket.has_task_thread(self.parked.pk)


class TestAnAnsweredContinuationThatHitsAUsageLimit(TransactionTestCase):
    """The owner's answer and the checkpoint its run resumes survive another interruption."""

    def setUp(self) -> None:
        ConfigSetting.objects.set_value("agent_harness", "pydantic_ai")
        ticket = planned_ticket()
        session = Session.objects.create(ticket=ticket, agent_id="agent-1")
        self.parked = Task.objects.create(ticket=ticket, session=session, phase="coding")
        TaskAttempt.objects.create(task=self.parked, result={"needs_user_input": True, "user_input_reason": "DB?"})
        self.history = _run("which database?", output="postgres or sqlite?")
        persist_parked_thread(self.parked, self.history)
        self.resume = schedule_resume(self.parked, answer="postgres")
        self.resume.claim(claimed_by="worker", lease_seconds=300)

    @staticmethod
    async def _rate_limited(_messages: object, _info: AgentInfo) -> AsyncIterator[str]:
        await asyncio.sleep(0)
        raise ModelHTTPError(status_code=429, model_name="m", body={"error": {"type": "rate_limit_error"}})
        yield ""

    def test_an_orphan_sweep_then_lease_park_keeps_the_live_conversation(self) -> None:
        history = _run("retain this", output="kept")
        Task.objects.filter(pk=self.resume.pk).update(lease_expires_at=timezone.now())
        assert Task.objects.reclaim_orphaned_claims() == 1
        outcome = HarnessOutcome(
            agent_text="",
            result_message=None,
            stuck_reason="lease lost for task: orphaned",
            lease_lost=True,
            thread=history,
        )

        retain_run_thread(self.resume, outcome.thread)
        attempt = _outcome_failure(self.resume, outcome, phase="coding")

        assert attempt is not None
        assert attempt.error.startswith("checkpoint_parked: lease lost")
        self.resume.refresh_from_db()
        self.resume.claim(claimed_by="successor")
        resumed = rehydrate_thread_for_resume(self.resume)
        assert resumed is not None
        assert resumed.ancestor == self.resume
        assert resumed.history == history

    def test_takeover_can_load_the_checkpoint_before_the_old_run_exits(self) -> None:
        old = harness_mod.resolve_harness(self.resume)
        assert isinstance(old, harness_mod.PydanticAiHarness)
        old.load_resume_thread()
        Task.objects.get(pk=self.resume.pk).park(not_before=timezone.now())
        successor = Task.objects.get(pk=self.resume.pk)
        successor.claim(claimed_by="successor")

        recovered = rehydrate_thread_for_resume(successor)

        assert recovered is not None
        assert recovered.history == self.history

    def test_direct_takeover_finds_the_replacement_history_before_the_run_settles(self) -> None:
        harness = harness_mod.resolve_harness(self.resume)
        assert isinstance(harness, harness_mod.PydanticAiHarness)
        source = harness.load_resume_thread()
        updated = _run("Use postgres", output="I will use postgres")
        retain_run_thread(self.resume, updated, replaces=source)

        Task.objects.filter(pk=self.resume.pk).update(lease_expires_at=timezone.now())
        successor = Task.objects.get(pk=self.resume.pk)
        successor.claim(claimed_by="successor")
        checkpoint = rehydrate_thread_for_resume(successor)

        assert checkpoint is not None
        assert checkpoint.ancestor == successor
        assert checkpoint.history == updated

    def test_the_successor_waits_for_a_previous_claims_in_flight_direction(self) -> None:
        text = "Keep the public API stable"
        assert SessionCommand.reserve(self.resume, text, "operator-command", "steer", queued=False) is None
        Task.objects.get(pk=self.resume.pk).park(not_before=timezone.now())
        successor = Task.objects.get(pk=self.resume.pk)
        successor.claim(claimed_by="successor")

        successor.admitted_at = timezone.now()
        successor.save(update_fields=["admitted_at"])
        with patch.object(harness_mod.PydanticAiHarness, "open", side_effect=AssertionError("harness opened")):
            attempt = run_agent(successor, phase="coding", overlay_skill_metadata={})

        assert attempt.error.startswith("checkpoint_parked: directions settling")
        successor.refresh_from_db()
        assert successor.status == Task.Status.PENDING
        assert successor.admitted_at is None
        assert successor.not_before is not None
        assert successor.not_before > timezone.now()
        _kept_closing_connection(self.resume, text, "operator-command", "accepted_current_turn")
        successor.refresh_from_db()
        assert successor.not_before is None
        assert SessionCommand.words_for_the_next_run(successor) == [f"[operator-command] {text}"]

    def test_unreadable_history_refuses_dispatch_and_keeps_the_checkpoint(self) -> None:
        raw = [{"not": "a message"}]
        self.resume.ticket.merge_extra(merge_into_dicts={"pydantic_ai_threads": {str(self.parked.pk): raw}})
        with patch.object(harness_mod.PydanticAiHarness, "open", side_effect=AssertionError("harness opened")):
            attempt = run_agent(self.resume, phase="coding", overlay_skill_metadata={})

        assert attempt.error.startswith("conversation_checkpoint_unreadable:")
        self.resume.ticket.refresh_from_db()
        assert self.resume.ticket.extra["pydantic_ai_threads"][str(self.parked.pk)] == raw

    def test_resume_uses_one_directions_read_before_loading_history(self) -> None:
        moments: list[bool] = []
        read = SessionCommand.words_for_the_next_run

        def read_directions(task: Task) -> list[str]:
            extra = Ticket.objects.get(pk=task.ticket_id).extra
            moments.append(str(self.parked.pk) in extra.get("pydantic_ai_threads", {}))
            return read(task)

        model = FunctionModel(stream_function=self._rate_limited)
        with (
            patch.object(harness_mod.PydanticAiHarness, "_resolve_model", return_value=model),
            patch.object(SessionCommand, "words_for_the_next_run", side_effect=read_directions),
        ):
            run_agent(self.resume, phase="coding", overlay_skill_metadata={})

        assert moments == [True]

    def test_the_parked_retry_resumes_the_answered_conversation(self) -> None:
        model = FunctionModel(stream_function=self._rate_limited)
        with (
            patch.object(harness_mod.PydanticAiHarness, "_resolve_model", lambda _self, _options, _run: model),
        ):
            attempt = run_agent(self.resume, phase="coding", overlay_skill_metadata={})

        self.resume.refresh_from_db()
        assert self.resume.status == Task.Status.PENDING
        assert "limit_parked: " in attempt.error
        resumed = rehydrate_thread_for_resume(self.resume)
        assert resumed is not None
        kept = len(self.history)
        assert resumed.history[:kept] == self.history
        [interrupted_request, interrupted_response] = resumed.history[kept:]
        assert "The user answered your earlier question: postgres" in repr(interrupted_request)
        assert interrupted_response.parts == []
