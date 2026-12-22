"""A coordinating session answers each message as its turn ends, in that message's own thread."""

import asyncio
import json
import threading
import time
from collections.abc import AsyncIterator, Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

import pytest
from claude_agent_sdk import AssistantMessage, ClaudeAgentOptions, ResultMessage, TextBlock
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from teatree.agents.coordinator_heartbeat import read_heartbeat
from teatree.agents.coordinator_session import current_turn_thread, deliver_turn_answer, start_queued_turn
from teatree.agents.live_control import UNASKED_TURN, ControlOutcome, LiveFence
from teatree.agents.live_idle import IdlePolicy, idle_policy_for
from teatree.agents.live_registry import shared_registry
from teatree.agents.reactive_envelope_recorders import (
    WorkItemOutcome,
    _maybe_record_answer_draft,
    record_reactive_envelopes,
)
from teatree.agents.runner_heartbeat import HeartbeatRuntime, drive_with_heartbeat
from teatree.agents.runner_outcomes import outcome_failure
from teatree.agents.runner_result import parse_result
from teatree.agents.runner_stream import HarnessOutcome
from teatree.agents.runner_watchdog import LoopWatchdog
from teatree.core.modelkit.phases import COORDINATING_PHASE
from teatree.core.models import (
    DeferredQuestion,
    DeferredQuestionAudit,
    PendingChatInjection,
    SessionCommand,
    Task,
    TaskAttempt,
    Ticket,
)
from teatree.core.models.known_issue import KnownIssue
from teatree.core.models.question_withheld import WITHHELD_ACTION
from teatree.core.models.thread_binding import AnswerFate, slack_command_id
from tests._db_failure import DEADLOCK, database_failure
from tests._scoped_sleep import sleep_recorded
from tests.factories import SessionFactory, TicketFactory
from tests.teatree_agents._sdk_fake import (
    InterruptibleSession,
    OneSessionHarness,
    assistant_text,
    cli_api_error,
    result_message,
)
from tests.teatree_agents.test_live_control_integration import _in_background
from tests.teatree_loop.slack_answer.test_coordinator_route import RecordingBackend

_SESSION = "0f1e2d3c-4b5a-4968-8776-655443322110"
_CHANNEL = "D1"
_TASK_PK = 7
_FIRST_TS = "100.1"
_SECOND_TS = "200.1"


def _envelope(answer: str) -> str:
    return json.dumps({"summary": "turn", "answer": {"text": answer}})


class _AnsweringSession(InterruptibleSession):
    def __init__(self) -> None:
        super().__init__([], session_id=_SESSION)
        self.prompts: list[str] = []

    async def follow_up(self, prompt: str) -> None:
        self.prompts.append(prompt)

    async def receive_response(self) -> AsyncIterator[Any]:
        text = _envelope(f"answer {len(self.prompts) + 1}")
        yield assistant_text(text)
        yield result_message(session_id=_SESSION, result=text)


_WEEKLY_LIMIT = "You've hit your weekly limit. It resets in 3 hours."


class _LimitedFollowUp(_AnsweringSession):
    async def receive_response(self) -> AsyncIterator[Any]:
        if not self.prompts:
            async for message in super().receive_response():
                yield message
            return
        yield assistant_text(_envelope("answer 2"))
        yield cli_api_error(_WEEKLY_LIMIT)
        yield result_message(session_id=_SESSION, subtype="error_during_execution", is_error=True, result=_WEEKLY_LIMIT)


def _until(condition: Callable[[], bool], what: str) -> None:
    deadline = time.monotonic() + 10
    while not condition():
        assert time.monotonic() < deadline, what
        time.sleep(0.01)


def _coordinating_task() -> Task:
    ticket = TicketFactory()
    for ts, text in ((_FIRST_TS, "first message"), (_SECOND_TS, "second message")):
        PendingChatInjection.record(channel=_CHANNEL, slack_ts=ts, text=text, overlay=ticket.overlay)
    return Task.objects.create(
        ticket=ticket,
        session=SessionFactory(ticket=ticket),
        phase=COORDINATING_PHASE,
        slack_origin={"channel": _CHANNEL, "slack_ts": _FIRST_TS, "asker_level": "admin"},
    )


def _answered(slack_ts: str) -> bool:
    return PendingChatInjection.objects.get(slack_ts=slack_ts).answered_at is not None


class TestACoordinatingSessionAnswersEachMessageAsItsTurnEnds(TransactionTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.task = _coordinating_task()
        self.backend = RecordingBackend()
        self.enterContext(patch("teatree.core.backend_factory.messaging_from_overlay", return_value=self.backend))

    def drive(self, session: _AnsweringSession, policy: IdlePolicy | None = None) -> HarnessOutcome:
        runtime = HeartbeatRuntime(
            watchdog=LoopWatchdog(max_runtime_seconds=30),
            heartbeat_interval=0.05,
            renew_lease=lambda _task: None,
            drain_reason=lambda: "",
            idle_policy=policy or IdlePolicy(window_seconds=3.0),
        )
        return asyncio.run(
            drive_with_heartbeat(self.task, "p", ClaudeAgentOptions(), OneSessionHarness(session), runtime=runtime)
        )

    def test_two_messages_into_one_live_session_give_two_replies_each_posted_before_the_session_closes(self) -> None:
        session = _AnsweringSession()
        driven = _in_background(lambda: self.drive(session))

        _until(lambda: bool(self.backend.replies), "the first answer was not posted while the session was open")
        _until(
            lambda: (shared_registry().facts(self.task.pk) or {}).get("state") == "idle",
            "the session did not go idle after the first answer",
        )
        facts = shared_registry().facts(self.task.pk)
        assert facts is not None
        assert self.backend.replies == [(_CHANNEL, _FIRST_TS, "answer 1")]

        asyncio.run(
            shared_registry().follow_up(
                self.task.pk,
                "second message",
                command_id=slack_command_id(self.task.ticket.overlay, _CHANNEL, _SECOND_TS),
                wait=1,
                fence=LiveFence(facts["attempt"], facts["generation"]),
            )
        )
        _until(lambda: len(self.backend.replies) == 2, "the second answer was not posted while the session was open")
        assert not driven.done()
        assert self.backend.replies == [(_CHANNEL, _FIRST_TS, "answer 1"), (_CHANNEL, _SECOND_TS, "answer 2")]

        outcome = driven.result(timeout=15)
        _maybe_record_answer_draft(self.task, parse_result(outcome.agent_text), phase=COORDINATING_PHASE)

        assert len(self.backend.replies) == 2, "the closing record answered a message that already had its reply"
        assert _answered(_FIRST_TS)
        assert _answered(_SECOND_TS)

    def test_a_follow_up_a_usage_limit_stopped_is_answered_under_its_own_message(self) -> None:
        driven = _in_background(lambda: self.drive(_LimitedFollowUp()))
        _until(
            lambda: (shared_registry().facts(self.task.pk) or {}).get("state") == "idle",
            "the session did not go idle after the first answer",
        )
        facts = shared_registry().facts(self.task.pk)
        assert facts is not None
        command_id = slack_command_id(self.task.ticket.overlay, _CHANNEL, _SECOND_TS)
        asyncio.run(
            shared_registry().follow_up(
                self.task.pk,
                "second message",
                command_id=command_id,
                wait=1,
                fence=LiveFence(facts["attempt"], facts["generation"]),
            )
        )
        outcome = driven.result(timeout=15)

        outcome_failure(self.task, outcome, phase=COORDINATING_PHASE)

        assert self.backend.replies == [(_CHANNEL, _FIRST_TS, "answer 1"), (_CHANNEL, _SECOND_TS, "answer 2")]
        assert outcome.turn_command == command_id

    def idle_in_the_seat(self) -> "Future[HarnessOutcome]":
        Task.objects.filter(pk=self.task.pk).update(
            status=Task.Status.CLAIMED, lease_expires_at=timezone.now() + timedelta(hours=1)
        )
        bounded = replace(idle_policy_for(COORDINATING_PHASE), window_seconds=12.0)
        driven = _in_background(lambda: self.drive(_AnsweringSession(), bounded))
        _until(
            lambda: (shared_registry().facts(self.task.pk) or {}).get("state") == "idle",
            "the session did not go idle after the first answer",
        )
        return driven

    def test_an_idle_session_closes_at_the_next_beat_once_another_coordinating_task_waits_for_the_seat(self) -> None:
        driven = self.idle_in_the_seat()
        time.sleep(0.3)
        assert not driven.done(), "the session closed although nobody waited for the seat"

        ticket = TicketFactory()
        Task.objects.create(
            ticket=ticket,
            session=SessionFactory(ticket=ticket),
            phase=COORDINATING_PHASE,
            slack_origin=self.task.slack_origin,
        )
        outcome = driven.result(timeout=5)

        assert outcome.stuck_reason is None
        assert not shared_registry().sessions()

    def test_a_message_queued_while_the_first_turn_runs_is_answered_in_its_own_thread_as_the_next_turn(self) -> None:
        release = threading.Event()

        class LongFirstTurn(_AnsweringSession):
            async def receive_response(self) -> AsyncIterator[Any]:
                if not self.prompts:
                    yield assistant_text("working")
                    await asyncio.to_thread(release.wait, 10)
                async for message in super().receive_response():
                    yield message

        resident = replace(idle_policy_for(COORDINATING_PHASE, resident=True), window_seconds=3.0)
        driven = _in_background(lambda: self.drive(LongFirstTurn(), resident))
        _until(lambda: shared_registry().facts(self.task.pk) is not None, "the session never went live")
        facts = shared_registry().facts(self.task.pk)
        assert facts is not None
        command_id = slack_command_id(self.task.ticket.overlay, _CHANNEL, _SECOND_TS)
        receipt = asyncio.run(
            shared_registry().follow_up(
                self.task.pk,
                "second message",
                command_id=command_id,
                wait=1,
                fence=LiveFence(facts["attempt"], facts["generation"]),
            )
        )
        SessionCommand.objects.create(
            command_id=command_id, ticket=self.task.ticket, task=self.task, text="second", outcome=receipt.outcome.value
        )
        assert receipt.outcome is ControlOutcome.ACCEPTED_NEXT_TURN
        assert current_turn_thread(self.task) == (_CHANNEL, _FIRST_TS)

        release.set()
        _until(lambda: len(self.backend.replies) == 2, "the queued message was not answered as the next turn")
        driven.result(timeout=15)

        assert self.backend.replies == [(_CHANNEL, _FIRST_TS, "answer 1"), (_CHANNEL, _SECOND_TS, "answer 2")]
        command = SessionCommand.objects.get(command_id=command_id)
        assert command.outcome == "accepted_new_turn"
        assert command.turn_ended_at is not None
        assert not SessionCommand.lost_turns(Task.objects.filter(pk=self.task.pk)).exists()

    def test_the_end_of_each_turn_wakes_the_answer_cycle_once(self) -> None:
        with patch("teatree.loops.coordinator_wake._wake_slack_answer") as wake:
            self.drive(_AnsweringSession(), IdlePolicy(window_seconds=0.2))

        assert wake.call_count == 1

    def test_the_message_a_run_was_started_from_ends_with_its_first_turn_and_moves_the_last_turn(self) -> None:
        started = SessionCommand.objects.create(
            command_id=slack_command_id(self.task.ticket.overlay, _CHANNEL, _FIRST_TS),
            ticket=self.task.ticket,
            task=self.task,
            text="first message",
            outcome="queued_followup",
        )
        Task.objects.filter(pk=self.task.pk).update(
            status=Task.Status.CLAIMED, claimed_at=timezone.now() + timedelta(seconds=1)
        )
        self.task.refresh_from_db()

        self.drive(_AnsweringSession(), IdlePolicy(window_seconds=0.0))

        started.refresh_from_db()
        assert self.backend.replies == [(_CHANNEL, _FIRST_TS, "answer 1")]
        assert started.turn_ended_at is not None
        assert read_heartbeat(self.task.ticket.overlay, live_tasks=None).last_turn_at == started.turn_ended_at


class TestDeliveringATurnAnswer(TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.task = _coordinating_task()
        self.backend = RecordingBackend()
        self.enterContext(patch("teatree.core.backend_factory.messaging_from_overlay", return_value=self.backend))
        self.workdir = Path(self.enterContext(TemporaryDirectory()))

    def follow_up_command(self, channel: str, slack_ts: str) -> str:
        return slack_command_id(self.task.ticket.overlay, channel, slack_ts)

    def test_a_turn_without_an_answer_posts_nothing(self) -> None:
        assert not deliver_turn_answer(self.task, json.dumps({"summary": "nothing to say"}))
        assert not deliver_turn_answer(self.task, "plain prose, no envelope")

        assert self.backend.replies == []

    def test_a_message_taken_while_the_answer_is_posted_keeps_its_turn_open(self) -> None:
        def take_another_while_posting(*_args: object, **_kwargs: object) -> AnswerFate:
            self.taken("slack:arrived-while-posting")
            return AnswerFate.POSTED

        self.taken("slack:answered")
        with patch("teatree.agents.coordinator_session.deliver_answer", side_effect=take_another_while_posting):
            assert deliver_turn_answer(self.task, _envelope("the answer"))

        ended = dict(SessionCommand.objects.values_list("command_id", "turn_ended_at"))
        assert ended["slack:answered"] is not None
        assert ended["slack:arrived-while-posting"] is None

    def test_a_turn_whose_answer_never_reached_slack_stays_open_and_replayable(self) -> None:
        self.taken("slack:unposted")
        Task.objects.filter(pk=self.task.pk).update(status=Task.Status.FAILED)

        with (
            patch("teatree.agents.coordinator_session.deliver_answer", side_effect=RuntimeError("delivery crashed")),
            pytest.raises(RuntimeError),
        ):
            deliver_turn_answer(self.task, _envelope("an answer Slack never took"))

        assert SessionCommand.objects.get(command_id="slack:unposted").turn_ended_at is None
        assert SessionCommand.lost_turns(Task.objects.filter(pk=self.task.pk)).exists()

    def test_a_later_turn_does_not_end_the_turn_whose_answer_was_lost_and_the_steer_that_joined_it(self) -> None:
        self.taken("slack:lost")
        self.taken("slack:steered-into-the-lost-turn")
        later = self.follow_up_command(_CHANNEL, _SECOND_TS)

        with (
            patch("teatree.agents.coordinator_session.deliver_answer", side_effect=RuntimeError("delivery crashed")),
            pytest.raises(RuntimeError),
        ):
            deliver_turn_answer(self.task, _envelope("lost"), "slack:lost")
        self.taken(later)
        assert deliver_turn_answer(self.task, _envelope("the later answer"), later)

        ended = {row.command_id: row for row in SessionCommand.objects.all()}
        assert (ended["slack:lost"].turn_ended_at, ended["slack:steered-into-the-lost-turn"].turn_ended_at) == (
            None,
            None,
        )
        assert (ended["slack:lost"].answer_fate, ended[later].answer_fate) == (AnswerFate.LOST, AnswerFate.POSTED)
        assert ended[later].turn_ended_at is not None
        Task.objects.filter(pk=self.task.pk).update(status=Task.Status.FAILED)
        lost = SessionCommand.lost_turns(Task.objects.filter(pk=self.task.pk))
        assert set(lost.values_list("command_id", flat=True)) == {"slack:lost", "slack:steered-into-the-lost-turn"}

    def test_the_running_turns_thread_is_that_of_the_turn_after_one_whose_answer_was_lost(self) -> None:
        later = self.follow_up_command(_CHANNEL, _SECOND_TS)
        PendingChatInjection.objects.filter(slack_ts=_SECOND_TS).update(thread_ts="150.1")
        self.taken_in_thread("slack:lost", "accepted_new_turn")
        with (
            patch("teatree.agents.coordinator_session.deliver_answer", side_effect=RuntimeError("delivery crashed")),
            pytest.raises(RuntimeError),
        ):
            deliver_turn_answer(self.task, _envelope("lost"), "slack:lost")
        self.taken(later, outcome="accepted_new_turn")
        assert deliver_turn_answer(self.task, _envelope("the later answer"), later)

        assert current_turn_thread(self.task) == (_CHANNEL, "150.1")

    def test_the_first_turn_of_a_new_run_does_not_end_a_command_the_dead_run_held(self) -> None:
        self.taken("slack:held-by-the-dead-run")
        Task.objects.filter(pk=self.task.pk).update(
            status=Task.Status.CLAIMED, claimed_at=timezone.now() + timedelta(seconds=1)
        )

        assert deliver_turn_answer(self.task, _envelope("the new run's first answer"))

        held = SessionCommand.objects.get(command_id="slack:held-by-the-dead-run")
        assert held.turn_ended_at is None
        assert held in SessionCommand.lost_turns(Task.objects.filter(pk=self.task.pk))

    def test_a_command_the_running_session_took_ends_with_its_turn(self) -> None:
        Task.objects.filter(pk=self.task.pk).update(
            status=Task.Status.CLAIMED, claimed_at=timezone.now() - timedelta(minutes=1)
        )
        self.taken("slack:taken-by-this-run")

        assert deliver_turn_answer(self.task, _envelope("the answer"))

        assert SessionCommand.objects.get(command_id="slack:taken-by-this-run").turn_ended_at is not None

    def test_a_turn_with_no_readable_result_ends_and_is_made_known(self) -> None:
        self.taken("slack:unreadable")

        assert not deliver_turn_answer(self.task, '{"summary": "turn", "answer": {"text": "cut off', "slack:unreadable")

        command = SessionCommand.objects.get(command_id="slack:unreadable")
        assert (command.turn_ended_at is not None, command.answer_fate) == (True, AnswerFate.UNREADABLE)
        assert KnownIssue.objects.filter(fingerprint__startswith="coordinator-turn-unreadable").exists()
        assert self.backend.replies == []

    def test_an_answer_held_on_an_approval_card_ends_its_turn_so_the_message_is_not_replayed(self) -> None:
        command = self.follow_up_command(_CHANNEL, _SECOND_TS)
        self.taken(command)

        with patch("teatree.agents.reactive_envelope_recorders.post_owner_answer", return_value=False):
            assert not deliver_turn_answer(self.task, _envelope("the answer"), command)

        assert DeferredQuestion.objects.filter(parked_task=self.task).exists()
        card_turn = SessionCommand.objects.get(command_id=command)
        assert (card_turn.turn_ended_at is not None, card_turn.answer_fate) == (True, AnswerFate.CARDED)

    def test_an_answer_withheld_for_its_length_ends_its_turn_like_one_held_on_a_card(self) -> None:
        command = self.follow_up_command(_CHANNEL, _SECOND_TS)
        self.taken(command)

        with patch("teatree.agents.reactive_envelope_recorders.post_owner_answer", return_value=False):
            assert not deliver_turn_answer(self.task, _envelope(" ".join(["word"] * 130)), command)

        assert DeferredQuestionAudit.objects.filter(action=WITHHELD_ACTION).exists()
        withheld_turn = SessionCommand.objects.get(command_id=command)
        assert (withheld_turn.turn_ended_at is not None, withheld_turn.answer_fate) == (True, AnswerFate.CARDED)

    def test_a_turn_that_had_nothing_to_post_ends_all_the_same(self) -> None:
        self.taken("slack:nothing-to-say")

        deliver_turn_answer(self.task, json.dumps({"summary": "nothing to say"}))

        nothing = SessionCommand.objects.get(command_id="slack:nothing-to-say")
        assert (nothing.turn_ended_at is not None, nothing.answer_fate) == (True, AnswerFate.NO_ANSWER)

    def test_a_steer_still_being_sent_when_the_turn_ends_is_of_that_turn(self) -> None:
        self.taken("slack:steer-in-flight", outcome="")

        deliver_turn_answer(self.task, _envelope("the answer"))
        SessionCommand.objects.filter(command_id="slack:steer-in-flight").update(outcome="accepted_current_turn")

        assert not SessionCommand.lost_turns(Task.objects.filter(pk=self.task.pk)).exists()

    def test_a_message_queued_for_the_next_turn_outlives_the_end_of_the_running_turn(self) -> None:
        self.taken("slack:queued", outcome=SessionCommand.QUEUED_FOR_NEXT_TURN)

        deliver_turn_answer(self.task, _envelope("the running turn's answer"))

        assert SessionCommand.objects.get(command_id="slack:queued").turn_ended_at is None

    def test_a_queued_message_whose_run_is_gone_before_its_turn_started_is_replayed(self) -> None:
        self.taken("slack:queued", outcome=SessionCommand.QUEUED_FOR_NEXT_TURN)
        Task.objects.filter(pk=self.task.pk).update(status=Task.Status.FAILED)

        lost = SessionCommand.lost_turns(Task.objects.filter(pk=self.task.pk))

        assert list(lost.values_list("command_id", flat=True)) == ["slack:queued"]

    def test_the_running_turns_thread_moves_to_the_queued_message_only_once_its_turn_starts(self) -> None:
        command_id = self.follow_up_command(_CHANNEL, _SECOND_TS)
        self.taken(command_id, outcome=SessionCommand.QUEUED_FOR_NEXT_TURN)
        PendingChatInjection.objects.filter(slack_ts=_SECOND_TS).update(thread_ts="150.1")

        before = current_turn_thread(self.task)
        start_queued_turn(self.task, command_id)

        assert before == (_CHANNEL, _FIRST_TS)
        assert current_turn_thread(self.task) == (_CHANNEL, "150.1")

    def test_the_running_turns_thread_is_that_of_the_open_turn_whatever_the_order_the_messages_arrived_in(self) -> None:
        command_id = self.follow_up_command(_CHANNEL, _SECOND_TS)
        PendingChatInjection.objects.filter(slack_ts=_SECOND_TS).update(thread_ts="150.1")
        running = self.taken_in_thread("slack:running", "accepted_new_turn")
        self.taken(command_id, outcome=SessionCommand.QUEUED_FOR_NEXT_TURN)
        steered = self.taken_in_thread("slack:steered", "accepted_current_turn")
        SessionCommand.end_turn([running.pk, steered.pk])

        start_queued_turn(self.task, command_id)

        assert current_turn_thread(self.task) == (_CHANNEL, "150.1")

    def taken_in_thread(self, command_id: str, outcome: str) -> SessionCommand:
        return SessionCommand.objects.create(
            command_id=command_id,
            ticket=self.task.ticket,
            task=self.task,
            text="and the deploy?",
            outcome=outcome,
            answer_channel=_CHANNEL,
            answer_thread_ts=_FIRST_TS,
        )

    def taken(self, command_id: str, *, outcome: str = "accepted_current_turn") -> None:
        SessionCommand.objects.create(
            command_id=command_id,
            ticket=self.task.ticket,
            task=self.task,
            text="and the deploy?",
            outcome=outcome,
        )

    def test_a_turn_that_chose_no_reply_posts_nothing(self) -> None:
        turn = json.dumps({"summary": "turn", "answer": {"no_reply": "only an aside between two colleagues"}})

        assert not deliver_turn_answer(self.task, turn)
        assert self.backend.replies == []

    def test_a_follow_up_is_answered_under_the_message_that_started_its_turn(self) -> None:
        assert deliver_turn_answer(
            self.task, _envelope("the follow-up answer"), self.follow_up_command(_CHANNEL, _SECOND_TS)
        )

        assert self.backend.replies == [(_CHANNEL, _SECOND_TS, "the follow-up answer")]

    def test_a_follow_up_whose_message_is_unknown_posts_nothing(self) -> None:
        assert not deliver_turn_answer(self.task, _envelope("lost"), self.follow_up_command(_CHANNEL, "999.9"))

        assert self.backend.replies == []

    def test_a_follow_up_from_another_channel_is_answered_in_that_channel_and_thread(self) -> None:
        PendingChatInjection.record(channel="D2", slack_ts="300.1", text="elsewhere", overlay=self.task.ticket.overlay)

        assert deliver_turn_answer(self.task, _envelope("over there"), self.follow_up_command("D2", "300.1"))

        assert self.backend.replies == [("D2", "300.1", "over there")]
        assert _answered("300.1")

    def test_a_mid_session_answer_past_the_contract_is_fitted_like_a_single_turn_answer(self) -> None:
        long_answer = "\n".join(f"line {n}" for n in range(1, 20))

        with patch("teatree.agents.coordinator_answer_contract.coordinator_workdir", return_value=self.workdir):
            assert deliver_turn_answer(self.task, _envelope(long_answer), self.follow_up_command(_CHANNEL, _SECOND_TS))

        [(_channel, _ts, posted)] = self.backend.replies
        assert "line 19" not in posted
        assert "Full text:" in posted

    def test_a_mid_session_answer_runs_its_actions_and_posts_their_receipts(self) -> None:
        actions = [{"kind": "request_work", "text": "add a dark mode"}]
        turn = json.dumps({"summary": "turn", "answer": {"text": "Asked the admins."}, "actions": actions})

        with patch(
            "teatree.agents.reactive_envelope_recorders.run_coordinator_actions", return_value=["Card 12 raised."]
        ) as run:
            assert deliver_turn_answer(self.task, turn, self.follow_up_command(_CHANNEL, _SECOND_TS))

        assert run.call_args.args[1] == actions
        assert self.backend.replies == [(_CHANNEL, _SECOND_TS, "Asked the admins.\nCard 12 raised.")]

    def handed_over(self, command_id: str, *, channel: str = "", thread_ts: str = "") -> None:
        SessionCommand.objects.create(
            command_id=command_id,
            ticket=self.task.ticket,
            task=self.task,
            text="Refine the start proposal",
            outcome="accepted_new_turn",
            answer_channel=channel,
            answer_thread_ts=thread_ts,
        )

    def test_a_handed_over_turn_with_no_stored_message_is_answered_in_the_thread_its_command_names(self) -> None:
        self.handed_over("slack:intake-refine", channel="C9", thread_ts="400.1")

        assert deliver_turn_answer(self.task, _envelope("the draft"), "slack:intake-refine")

        assert self.backend.replies == [("C9", "400.1", "the draft")]
        assert current_turn_thread(self.task) == ("C9", "400.1")

    def test_a_handed_over_turn_with_no_thread_runs_its_actions_and_posts_nothing(self) -> None:
        self.handed_over("escalation:42")
        actions = [{"kind": "message_peer", "ticket": "https://gitlab.example/g/p/-/issues/9", "text": "go on"}]
        turn = json.dumps({"summary": "turn", "answer": {"text": "Told the task."}, "actions": actions})

        with patch("teatree.agents.reactive_envelope_recorders.run_coordinator_actions", return_value=[]) as run:
            assert not deliver_turn_answer(self.task, turn, "escalation:42")

        assert run.call_args.args[1] == actions
        assert self.backend.replies == []
        assert not DeferredQuestion.objects.exists()
        no_thread = SessionCommand.objects.get(command_id="escalation:42")
        assert (no_thread.turn_ended_at is not None, no_thread.answer_fate) == (True, AnswerFate.NO_THREAD)

    def test_a_message_already_answered_is_not_answered_twice(self) -> None:
        command = self.follow_up_command(_CHANNEL, _SECOND_TS)

        assert deliver_turn_answer(self.task, _envelope("once"), command)
        assert deliver_turn_answer(self.task, _envelope("again"), command)

        assert self.backend.replies == [(_CHANNEL, _SECOND_TS, "once")]


_CARD_ROOT = "500.1"
_ADMIN_IN_CARD_THREAD = "500.5"


class TestATurnEndThatLosesADeadlock(TransactionTestCase):
    def test_the_turn_is_stamped_on_the_next_try(self) -> None:
        task = _coordinating_task()
        SessionCommand.objects.create(
            command_id="slack:answered",
            ticket=task.ticket,
            task=task,
            text="and the deploy?",
            outcome="accepted_current_turn",
        )
        victim_once = [database_failure(DEADLOCK)]
        stamp = SessionCommand.end_turn

        def end_turn(commands: list[int], fate: AnswerFate) -> None:
            if victim_once:
                raise victim_once.pop()
            stamp(commands, fate)

        with (
            patch("teatree.core.backend_factory.messaging_from_overlay", return_value=RecordingBackend()),
            patch.object(SessionCommand, "end_turn", end_turn),
            sleep_recorded(),
        ):
            deliver_turn_answer(task, _envelope("the answer"))

        assert SessionCommand.objects.get(command_id="slack:answered").turn_ended_at is not None


class TestAnAnswerIsPostedOnce(TestCase):
    """The turn end and the result recorder both deliver a coordinator answer; Slack shows it once."""

    def setUp(self) -> None:
        super().setUp()
        self.backend = RecordingBackend()
        self.enterContext(patch("teatree.core.backend_factory.messaging_from_overlay", return_value=self.backend))

    def card_thread_task(self) -> Task:
        ticket = TicketFactory()
        PendingChatInjection.record(
            channel=_CHANNEL, slack_ts=_ADMIN_IN_CARD_THREAD, text="where is it?", overlay=ticket.overlay
        )
        return Task.objects.create(
            ticket=ticket,
            session=SessionFactory(ticket=ticket),
            phase=COORDINATING_PHASE,
            slack_origin={
                "channel": _CHANNEL,
                "slack_ts": _CARD_ROOT,
                "coalesced_ts": [_ADMIN_IN_CARD_THREAD, _CARD_ROOT],
                "asker_level": "admin",
            },
        )

    def record(self, task: Task, answer: str, **kwargs: Any) -> None:
        _maybe_record_answer_draft(task, parse_result(_envelope(answer)), phase=COORDINATING_PHASE, **kwargs)

    def test_a_card_thread_answer_is_posted_once_and_the_admin_message_is_answered(self) -> None:
        task = self.card_thread_task()

        assert deliver_turn_answer(task, _envelope("the answer"))
        self.record(task, "the answer")

        assert self.backend.replies == [(_CHANNEL, _CARD_ROOT, "the answer")]
        assert _answered(_ADMIN_IN_CARD_THREAD)

    def test_the_recorder_adding_a_tracking_note_does_not_post_the_answer_again(self) -> None:
        task = self.card_thread_task()

        assert deliver_turn_answer(task, _envelope("the answer"))
        self.record(
            task, "the answer", notes=[WorkItemOutcome(url="https://gitlab.example/g/p/-/issues/9").thread_note()]
        )

        assert self.backend.replies == [(_CHANNEL, _CARD_ROOT, "the answer")]

    def test_a_follow_up_answer_delivered_at_turn_end_is_not_reposted_by_the_recorder(self) -> None:
        task = _coordinating_task()
        command = slack_command_id(task.ticket.overlay, _CHANNEL, _SECOND_TS)

        assert deliver_turn_answer(task, _envelope("the follow-up answer"), command)
        self.record(Task.objects.get(pk=task.pk), "the follow-up answer")

        assert self.backend.replies == [(_CHANNEL, _SECOND_TS, "the follow-up answer")]

    def test_an_answer_whose_stamps_were_lost_after_the_post_is_not_posted_again_because_the_ledger_holds_it(
        self,
    ) -> None:
        task = self.card_thread_task()
        assert deliver_turn_answer(task, _envelope("the answer"))
        PendingChatInjection.objects.update(answered_at=None)
        task.slack_origin = {key: value for key, value in task.slack_origin.items() if key != "last_answer"}
        task.save(update_fields=["slack_origin"])

        self.record(task, "the answer")

        assert self.backend.replies == [(_CHANNEL, _CARD_ROOT, "the answer")]

    def test_an_answer_written_before_a_usage_limit_stopped_the_turn_is_still_delivered(self) -> None:
        task = self.card_thread_task()
        refused = ResultMessage(
            subtype="error_during_execution",
            duration_ms=1,
            duration_api_ms=1,
            is_error=True,
            num_turns=1,
            session_id="s1",
            result="You've hit your weekly limit. It resets in 3 hours.",
        )
        outcome = HarnessOutcome(
            agent_text=_envelope("the answer"), result_message=refused, stuck_reason=None, provider_error="rate_limit"
        )

        outcome_failure(task, outcome, phase=COORDINATING_PHASE)

        assert self.backend.replies == [(_CHANNEL, _CARD_ROOT, "the answer")]
        task.refresh_from_db()
        assert task.status == Task.Status.PENDING

    def test_a_recorder_answer_the_turns_never_delivered_is_still_posted(self) -> None:
        task = self.card_thread_task()

        self.record(task, "only the recorder had it")

        assert self.backend.replies == [(_CHANNEL, _CARD_ROOT, "only the recorder had it")]
        assert _answered(_ADMIN_IN_CARD_THREAD)

    def test_a_new_answer_on_a_later_turn_is_still_posted(self) -> None:
        task = _coordinating_task()

        assert deliver_turn_answer(task, _envelope("first answer"))
        assert deliver_turn_answer(
            task, _envelope("second answer"), slack_command_id(task.ticket.overlay, _CHANNEL, _SECOND_TS)
        )

        assert self.backend.replies == [(_CHANNEL, _FIRST_TS, "first answer"), (_CHANNEL, _SECOND_TS, "second answer")]


class _SlowSecondTurn(InterruptibleSession):
    def __init__(self) -> None:
        super().__init__([], session_id=_SESSION)
        self.prompts: list[str] = []

    async def follow_up(self, prompt: str) -> None:
        self.prompts.append(prompt)

    async def receive_response(self) -> AsyncIterator[Any]:
        if self.prompts:
            await asyncio.sleep(0.3)
            yield AssistantMessage(content=[TextBlock(text="second")], model="m", usage={"input_tokens": 151_000})
        else:
            yield assistant_text("first")
        yield result_message(
            session_id=_SESSION, result="turn", model_usage={"m": {"contextWindow": 151_000, "inputTokens": 1}}
        )


def test_idle_time_does_not_count_against_the_runtime_ceiling_and_a_full_model_window_closes_the_session() -> None:
    session = _SlowSecondTurn()
    task = Task(pk=_TASK_PK, phase=COORDINATING_PHASE, ticket=Ticket())
    runtime = HeartbeatRuntime(
        watchdog=LoopWatchdog(max_runtime_seconds=1),
        heartbeat_interval=0.02,
        renew_lease=lambda _task: None,
        drain_reason=lambda: "",
        idle_policy=idle_policy_for(COORDINATING_PHASE),
    )

    with ThreadPoolExecutor(1) as worker:
        driven = worker.submit(
            lambda: asyncio.run(
                drive_with_heartbeat(task, "p", ClaudeAgentOptions(), OneSessionHarness(session), runtime=runtime)
            )
        )
        _until(lambda: any(row["state"] == "idle" for row in shared_registry().sessions()), "no idle window opened")
        time.sleep(1.3)
        facts = shared_registry().facts(_TASK_PK)
        assert facts is not None
        receipt = asyncio.run(
            shared_registry().follow_up(
                _TASK_PK, "late", command_id="late", wait=1, fence=LiveFence(facts["attempt"], facts["generation"])
            )
        )
        outcome = driven.result(timeout=10)

    assert receipt.outcome is ControlOutcome.ACCEPTED_NEW_TURN
    assert outcome.stuck_reason is None
    assert outcome.context_tokens == 151_000
    assert len(session.prompts) == 1
    assert not shared_registry().sessions()


class TestACoordinatorKilledMidSessionIsAnsweredAgain(TestCase):
    def test_its_expired_lease_is_requeued_and_the_next_attempt_answers_the_same_message(self) -> None:
        task = _coordinating_task()
        lapsed = timezone.now() - timedelta(minutes=30)
        Task.objects.filter(pk=task.pk).update(
            status=Task.Status.CLAIMED,
            claimed_by="worker-killed",
            claimed_by_session="s",
            claimed_at=lapsed,
            lease_expires_at=lapsed,
        )
        backend = RecordingBackend()

        assert Task.objects.reclaim_orphaned_claims() == 1
        claimed = Task.objects.claim_next_pending(claimed_by="worker-restarted")

        assert claimed is not None
        assert claimed.pk == task.pk
        with patch("teatree.core.backend_factory.messaging_from_overlay", return_value=backend):
            assert deliver_turn_answer(claimed, _envelope("back after the restart"))
        assert backend.replies == [(_CHANNEL, _FIRST_TS, "back after the restart")]


class TestTheNextMessageContinuesTheConversationWhileItsWindowHasRoom(TestCase):
    def conversation_ended_at(self, phase: str, context_tokens: int) -> TaskAttempt:
        ticket = TicketFactory()
        task = Task.objects.create(ticket=ticket, session=SessionFactory(ticket=ticket), phase=phase)
        return TaskAttempt.objects.create(task=task, context_tokens=context_tokens, context_window_tokens=1_000_000)

    def test_a_coordinator_conversation_past_150k_tokens_is_continued(self) -> None:
        assert not self.conversation_ended_at(COORDINATING_PHASE, 179_464).cannot_continue_its_conversation()

    def test_a_coordinator_conversation_that_filled_its_window_is_not_continued(self) -> None:
        assert self.conversation_ended_at(COORDINATING_PHASE, 1_000_000).cannot_continue_its_conversation()

    def test_any_other_phase_follows_the_same_window(self) -> None:
        assert not self.conversation_ended_at("coding", 999_999).cannot_continue_its_conversation()
        assert self.conversation_ended_at("coding", 1_000_000).cannot_continue_its_conversation()


class _PostingBackend(RecordingBackend):
    """Records the messages of their own beside the replies; both confirm."""

    def __init__(self) -> None:
        super().__init__()
        self.posts: list[tuple[str, str, str]] = []
        self.as_bot: list[bool] = []

    def post_routed(self, *, channel: str, text: str, thread_ts: str = "", as_bot: bool = False) -> dict[str, object]:
        self.posts.append((channel, thread_ts, text))
        self.as_bot.append(as_bot)
        return {"ok": True, "ts": f"9{len(self.posts)}.1"}


class TestAnAnswerGoesUnderTheMessageItAnswers(TestCase):
    """The coordinator began in the thread of card A; a status about merge request B must not land there."""

    CARD_A_ROOT = "100.1"
    STATUS = "<https://gitlab.com/group/project/-/merge_requests/9|Wait for the server answer> is merged."

    def setUp(self) -> None:
        ticket = TicketFactory()
        self.task = Task.objects.create(
            ticket=ticket,
            session=SessionFactory(ticket=ticket),
            phase=COORDINATING_PHASE,
            slack_origin={"channel": _CHANNEL, "slack_ts": self.CARD_A_ROOT, "asker_level": "admin"},
        )
        self.backend = _PostingBackend()
        self.enterContext(patch("teatree.core.backend_factory.messaging_from_overlay", return_value=self.backend))

    def test_instruction_only_input_does_not_move_the_active_reply_thread(self) -> None:
        for key, channel, root, instruction_only in (
            ("slack-direction", _CHANNEL, "500.1", False),
            ("cli-direction", "", "", True),
        ):
            SessionCommand.objects.create(
                command_id=key,
                ticket=self.task.ticket,
                task=self.task,
                outcome=ControlOutcome.ACCEPTED_CURRENT_TURN,
                answer_channel=channel,
                answer_thread_ts=root,
                instruction_only=instruction_only,
            )
        assert current_turn_thread(self.task) == (_CHANNEL, "500.1")

    def test_an_unasked_turns_answer_is_a_message_of_its_own_and_the_final_record_adds_nothing(self) -> None:
        assert deliver_turn_answer(self.task, _envelope(self.STATUS), UNASKED_TURN)
        record_reactive_envelopes(self.task, parse_result(_envelope(self.STATUS)), phase=COORDINATING_PHASE)

        [(channel, thread, text)] = self.backend.posts
        assert (channel, thread) == (_CHANNEL, "")
        assert "Wait for the server answer" in text
        assert self.backend.as_bot == [True]
        assert self.backend.replies == []

    def test_two_unasked_answers_are_two_messages(self) -> None:
        deliver_turn_answer(self.task, _envelope(self.STATUS), UNASKED_TURN)
        deliver_turn_answer(self.task, _envelope("Nothing else moved."), UNASKED_TURN)

        assert [thread for _, thread, _ in self.backend.posts] == ["", ""]

    def test_the_tasks_first_turn_still_answers_the_message_that_started_it(self) -> None:
        assert deliver_turn_answer(self.task, _envelope("Looking at it."))

        assert [(channel, ts) for channel, ts, _ in self.backend.replies] == [(_CHANNEL, self.CARD_A_ROOT)]
        assert self.backend.posts == []

    def test_an_admin_message_steered_into_an_unasked_turn_is_answered_under_itself(self) -> None:
        overlay = self.task.ticket.overlay
        PendingChatInjection.record(channel=_CHANNEL, slack_ts="500.1", text="and the other one?", overlay=overlay)
        SessionCommand.objects.create(
            command_id=slack_command_id(overlay, _CHANNEL, "500.1"),
            ticket=self.task.ticket,
            task=self.task,
            text="and the other one?",
            outcome=ControlOutcome.ACCEPTED_CURRENT_TURN,
            answer_channel=_CHANNEL,
            answer_thread_ts="400.1",
        )

        assert deliver_turn_answer(self.task, _envelope("Both are merged."), UNASKED_TURN)

        assert [(channel, ts) for channel, ts, _ in self.backend.replies] == [(_CHANNEL, "500.1")]
        assert self.backend.posts == []
