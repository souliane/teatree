"""Owner card replies through the recorder and answer cycle."""

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase

from teatree.core.models import DeferredQuestion, OperatorIdentity, PendingChatInjection, Session, Ticket
from teatree.core.models.deferred_question import DeferredQuestionAudit
from teatree.core.models.question_actions import UNROUTED_AUDIT_ACTION
from teatree.core.question_heal import live_owner_questions
from teatree.loop.inbound_reading import InboundIntent, InboundReading, ReadingSource
from teatree.loop.question_binding import cards_in_thread
from teatree.loop.scanners.askuserquestion_reply import AskUserQuestionReplyScanner
from teatree.loop.scanners.slack_dm_recorder import SlackDmRecorder
from teatree.loop.slack_answer.cycle import run_slack_answer_cycle
from teatree.loop.slack_answer.foreign_operator import UNKNOWN_ASKER_REFUSAL
from teatree.types import RawAPIDict
from tests._owner_channel import OWNER_CARD, OWNER_SLACK_ID
from tests._thread_card_kit import (
    CHANNEL,
    Backend,
    Sender,
    action_card,
    assert_one_coordinator_task,
    open_card,
    owner_event,
    run_cycle,
)


def _bot_reminder(ts: str, root: str) -> RawAPIDict:
    return {
        "ts": ts,
        "thread_ts": root,
        "user": "UBOT",
        "bot_id": "B_BOT_SELF",
        "channel": CHANNEL,
        "text": "Still waiting for your answer.",
    }


def _api_owner_reply(ts: str, root: str, text: str = "approve") -> RawAPIDict:
    return {
        "type": "message",
        "channel_type": "im",
        "ts": ts,
        "thread_ts": root,
        "user": OWNER_SLACK_ID,
        "channel": CHANNEL,
        "text": text,
        "team": "T1",
        "app_id": "A_OWNER_SCRIPT",
        "api_app_id": "A_OWNER_SCRIPT",
        "parent_user_id": "UBOT",
        "blocks": [{"type": "rich_text", "elements": []}],
    }


class TestThreadCardReplies(TestCase):
    def _assert_owner_burst_starts_one_coordinator(self, size: int) -> None:
        card = open_card("336.1")
        backend = Backend(user_id=OWNER_SLACK_ID)
        timestamps = [f"336.{index + 10}" for index in range(size)]
        for timestamp in timestamps:
            reply = owner_event(backend, ts=timestamp, root="336.1", text=f"Explain part {timestamp}?")
            assert reply is not None

        for _ in range(4):
            run_cycle(backend)

        card.refresh_from_db()
        assert_one_coordinator_task(card, timestamps)
        assert card.is_pending
        assert backend.replies == []
        assert not card.audits.filter(action=UNROUTED_AUDIT_ACTION).exists()
        delegated = PendingChatInjection.objects.filter(
            slack_ts__in=timestamps, answer_kind=PendingChatInjection.AnswerKind.DELEGATED
        )
        assert delegated.count() == size

    def test_two_coalesced_replies_start_one_coordinator_across_cycles(self) -> None:
        self._assert_owner_burst_starts_one_coordinator(2)

    def test_four_coalesced_replies_start_one_coordinator_across_cycles(self) -> None:
        self._assert_owner_burst_starts_one_coordinator(4)

    def test_an_audit_on_another_channel_does_not_hide_a_new_reply(self) -> None:
        older_card = open_card("599.1")
        backend = Backend(user_id=OWNER_SLACK_ID)
        for index in range(10):
            timestamp = f"599.{index + 10}"
            assert owner_event(backend, ts=timestamp, root="", text="Thanks for the update") is not None
            DeferredQuestionAudit.objects.create(
                question=older_card, action=UNROUTED_AUDIT_ACTION, note=timestamp, resolver_id="card_discussion"
            )
        other_card = DeferredQuestion.record("Other channel?", slack_channel="D2", slack_ts="600.1", card=OWNER_CARD)
        DeferredQuestionAudit.objects.create(
            question=other_card, action=UNROUTED_AUDIT_ACTION, note="600.2", resolver_id="card_discussion"
        )
        reply = owner_event(backend, ts="600.2", root="", text="Thanks for the update")
        assert reply is not None

        report = run_slack_answer_cycle(
            messaging_resolver=lambda _overlay: backend,
            reader=lambda _text: InboundReading(
                intent=InboundIntent.FYI, answerable=False, work_summary="", source=ReadingSource.HEURISTIC
            ),
        )

        reply.refresh_from_db()
        assert report.processed == 11
        assert reply.answer_kind == PendingChatInjection.AnswerKind.ACK

    def test_nested_card_reply_binds_by_thread_membership(self) -> None:
        card = open_card("200.2")
        backend = Backend(user_id=OWNER_SLACK_ID)
        backend.thread_replies["200.1"] = [{"ts": "200.1"}, {"ts": "200.2", "thread_ts": "200.1"}]
        reply = owner_event(backend, ts="200.3", root="200.1")
        assert reply is not None

        report = run_cycle(backend)

        card.refresh_from_db()
        reply.refresh_from_db()
        assert card.answer_text == "Approve"
        assert reply.answer_kind == PendingChatInjection.AnswerKind.QUESTION_REPLY
        assert not live_owner_questions()
        assert report.answered_question == 1
        assert backend.reads == ["200.1"]

    def test_root_fast_path_honors_channel_and_reply_time(self) -> None:
        open_card("201.1")
        backend = Backend(user_id=OWNER_SLACK_ID)

        assert cards_in_thread(channel="D_OTHER", thread_ts="201.1", before_ts="201.2", backend=backend)[0] == []
        assert cards_in_thread(channel=CHANNEL, thread_ts="201.1", before_ts="201.1", backend=backend)[0] == []
        assert backend.reads == []

    def test_a_later_unrelated_card_does_not_join_a_root_card_thread(self) -> None:
        root = open_card("260.1")
        unrelated = open_card("260.5")
        backend = Backend(user_id=OWNER_SLACK_ID)
        backend.thread_replies["260.1"] = [{"ts": "260.1"}, _bot_reminder("260.2", "260.1")]
        reply = owner_event(backend, ts="260.9", root="260.1")
        assert reply is not None

        run_cycle(backend)

        root.refresh_from_db()
        unrelated.refresh_from_db()
        assert root.answer_text == "Approve"
        assert unrelated.is_pending
        assert backend.reads == ["260.1"]

    def test_api_posted_owner_reply_binds_a_root_card_that_holds_bot_reminders(self) -> None:
        decoy = open_card("250.1")
        card = open_card("300.1")
        backend = Backend(user_id=OWNER_SLACK_ID)
        reminders = [_bot_reminder("300.2", "300.1"), _bot_reminder("300.3", "300.1")]
        backend.thread_replies["300.1"] = [{"ts": "300.1"}, *reminders]

        recorded = SlackDmRecorder(backend=backend).record_events([*reminders, _api_owner_reply("300.4", "300.1")])

        assert recorded == 1, "the recorder kept something other than the owner's reply"
        with self.assertLogs("teatree.loop.question_binding", level="INFO") as logs:
            report = run_cycle(backend)
            card.refresh_from_db()
            decoy.refresh_from_db()
            assert card.resolved_via == DeferredQuestion.ResolvedVia.SLACK
            assert card.answer_text == "Approve", "the bound answer did not use the card's option label"
        assert decoy.is_pending
        assert report.answered_question == 1
        assert not live_owner_questions()
        decoy.refresh_from_db()
        assert decoy.answer_text == "Approve"
        assert decoy.audits.filter(action="coordinated").exists()
        assert backend.reads == []
        assert any("bound question" in line and "key=root" in line for line in logs.output)

    def test_api_user_token_reply_with_api_app_id_binds_nested_card(self) -> None:
        card = open_card("330.2")
        backend = Backend(user_id=OWNER_SLACK_ID)
        backend.thread_replies["330.1"] = [{"ts": "330.1"}, {"ts": "330.2", "thread_ts": "330.1"}]
        event = {**_api_owner_reply("330.3", "330.1"), "api_app_id": "A_OWNER_SCRIPT"}

        recorded = SlackDmRecorder(backend=backend).record_events([event])
        report = run_cycle(backend)

        card.refresh_from_db()
        assert recorded == 1
        assert card.answer_text == "Approve"
        assert report.answered_question == 1

    def test_registered_requesters_app_reply_binds_only_its_ticket_card(self) -> None:
        user = get_user_model().objects.create_superuser(username="alice", email="", password="unused")
        OperatorIdentity.objects.create(user=user, platform="github", handle="alice", external_id="123")
        OperatorIdentity.objects.create(user=user, platform="slack", handle="U-OP")
        ticket = Ticket.objects.create(requested_by="github:alice")
        card = open_card("331.2")
        card.task_session = Session.objects.create(ticket=ticket)
        card.save(update_fields=["task_session"])
        backend = Backend(user_id=OWNER_SLACK_ID)
        backend.thread_replies["331.1"] = [{"ts": "331.1"}, {"ts": "331.2", "thread_ts": "331.1"}]
        event = {**_api_owner_reply("331.3", "331.1"), "user": "U-OP"}

        recorded = SlackDmRecorder(backend=backend).record_events([event])
        report = run_cycle(backend)

        card.refresh_from_db()
        assert recorded == 1
        assert report.answered_question == 1
        assert card.answer_text == "Approve"

    def test_owner_free_text_starts_the_coordinator_and_leaves_the_card_pending(self) -> None:
        card = open_card("335.1")
        backend = Backend(user_id=OWNER_SLACK_ID)
        backend.message_meta["335.2"] = {"ts": "335.2", "thread_ts": "335.1"}
        reply = owner_event(backend, ts="335.2", root="335.1", text="Something else")
        assert reply is not None

        report = run_cycle(backend)

        card.refresh_from_db()
        reply.refresh_from_db()
        assert_one_coordinator_task(card, ["335.2"])
        assert card.is_pending
        assert reply.answer_kind == PendingChatInjection.AnswerKind.DELEGATED
        assert report.dispatched == 1
        assert backend.replies == []
        assert {emoji for _channel, _ts, emoji in backend.reactions} == {"eyes"}

    def test_owner_question_outside_card_options_starts_one_coordinator_and_no_notice(self) -> None:
        card = open_card("336.1")
        backend = Backend(user_id=OWNER_SLACK_ID)
        backend.message_meta["336.2"] = {"ts": "336.2", "thread_ts": "336.1"}
        reply = owner_event(backend, ts="336.2", root="336.1", text="What does this change?")
        assert reply is not None

        run_cycle(backend)
        run_cycle(backend)

        card.refresh_from_db()
        reply.refresh_from_db()
        assert_one_coordinator_task(card, ["336.2"])
        assert card.is_pending
        assert reply.answer_kind == PendingChatInjection.AnswerKind.DELEGATED
        assert backend.replies == []
        assert not card.audits.filter(action=UNROUTED_AUDIT_ACTION).exists()

    def test_top_level_instruction_with_one_option_card_reaches_answerer(self) -> None:
        card = open_card("335.3")
        backend = Backend(user_id=OWNER_SLACK_ID)
        reply = owner_event(backend, ts="335.4", root="", text="Something else")
        assert reply is not None

        report = run_cycle(backend)

        card.refresh_from_db()
        reply.refresh_from_db()
        assert card.is_pending
        assert reply.answer_kind == PendingChatInjection.AnswerKind.DELEGATED
        assert report.dispatched == 1
        assert backend.replies == []

    def test_top_level_question_with_one_option_card_reaches_answerer(self) -> None:
        card = open_card("335.5")
        backend = Backend(user_id=OWNER_SLACK_ID)
        reply = owner_event(backend, ts="335.6", root="", text="What is the status of the build?")
        assert reply is not None

        report = run_cycle(backend)

        card.refresh_from_db()
        reply.refresh_from_db()
        assert card.is_pending
        assert reply.answer_kind == PendingChatInjection.AnswerKind.DELEGATED
        assert report.dispatched == 1
        assert backend.replies == []

    def test_scanner_then_cycle_log_one_thread_decision_and_read_once(self) -> None:
        card = open_card("335.8")
        backend = Backend(user_id=OWNER_SLACK_ID)
        backend.thread_replies["335.7"] = [{"ts": "335.7"}, {"ts": "335.8"}]
        reply = owner_event(backend, ts="335.9", root="335.7", text="Approve")
        assert reply is not None

        with self.assertLogs("teatree.loop.question_binding", level="INFO") as logs:
            with patch.object(backend, "get_permalink", return_value=""):
                AskUserQuestionReplyScanner(backend=backend).scan()
            run_cycle(backend)

        card.refresh_from_db()
        assert card.answer_text == "Approve"
        assert sum("335.9" in line for line in logs.output) == 1
        assert backend.reads == ["335.7"]

    def test_tap_only_and_option_cards_in_one_thread_bind_the_option(self) -> None:
        action = action_card("336.12")
        option = open_card("336.13")
        backend = Backend(user_id=OWNER_SLACK_ID)
        backend.thread_replies["336.11"] = [{"ts": "336.11"}, {"ts": "336.12"}, {"ts": "336.13"}]
        reply = owner_event(backend, ts="336.14", root="336.11", text="Approve")
        assert reply is not None

        run_cycle(backend)

        action.refresh_from_db()
        option.refresh_from_db()
        assert action.is_pending
        assert option.answer_text == "Approve"

    def test_second_coalesced_id_reply_selects_its_own_card_and_logs_both_rows(self) -> None:
        first = open_card("336.2")
        second = open_card("336.3")
        backend = Backend(user_id=OWNER_SLACK_ID)
        backend.thread_replies["336.1"] = [{"ts": "336.1"}, {"ts": "336.2"}, {"ts": "336.3"}]
        first_reply = owner_event(backend, ts="336.4", root="336.1", text="approve")
        second_reply = owner_event(backend, ts="336.5", root="336.1", text=f"#{second.pk} decline")
        assert first_reply is not None
        assert second_reply is not None

        with self.assertLogs("teatree.loop.question_binding", level="INFO") as logs:
            run_cycle(backend)

        first.refresh_from_db()
        second.refresh_from_db()
        assert first.is_pending
        assert second.answer_text == "Decline"
        assert sum("336.4" in line for line in logs.output) == 1
        assert sum("336.5" in line for line in logs.output) == 1

    def test_each_row_of_an_unsplit_card_thread_turn_has_a_decision_log(self) -> None:
        card = open_card("336.6")
        backend = Backend(user_id=OWNER_SLACK_ID)
        backend.message_meta["336.7"] = {"ts": "336.7", "thread_ts": "336.6"}
        owner_event(backend, ts="336.7", root="336.6", text="maybe")
        owner_event(backend, ts="336.8", root="336.6", text="later")

        with self.assertLogs("teatree.loop.question_binding", level="INFO") as logs:
            run_cycle(backend)

        card.refresh_from_db()
        assert card.is_pending
        assert sum("336.7" in line for line in logs.output) == 1
        assert sum("336.8" in line for line in logs.output) == 1

    def test_addressed_action_card_discussion_starts_the_coordinator(self) -> None:
        card = action_card("337.1")
        backend = Backend(user_id=OWNER_SLACK_ID)
        backend.message_meta["337.2"] = {"ts": "337.2", "thread_ts": "337.1"}
        reply = owner_event(backend, ts="337.2", root="337.1", text=f"#{card.pk} Accept")
        assert reply is not None

        run_cycle(backend)

        card.refresh_from_db()
        reply.refresh_from_db()
        assert_one_coordinator_task(card, ["337.2"])
        assert card.is_pending
        assert reply.answer_kind == PendingChatInjection.AnswerKind.DELEGATED
        assert backend.replies == []

    def test_api_post_by_other_user_in_card_thread_is_not_recorded(self) -> None:
        open_card("338.1")
        backend = Backend(user_id=OWNER_SLACK_ID)
        event = {**_api_owner_reply("338.2", "338.1"), "user": "U_OTHER"}

        assert SlackDmRecorder(backend=backend).record_events([event]) == 0
        assert not PendingChatInjection.objects.filter(slack_ts="338.2").exists()

    def test_api_bot_post_in_card_thread_is_not_recorded(self) -> None:
        open_card("339.1")
        backend = Backend(user_id=OWNER_SLACK_ID)
        event = {**_api_owner_reply("339.2", "339.1"), "bot_id": "B_OTHER"}

        assert SlackDmRecorder(backend=backend).record_events([event]) == 0
        assert not PendingChatInjection.objects.filter(slack_ts="339.2").exists()

    def test_own_api_post_in_card_thread_is_not_recorded(self) -> None:
        open_card("340.1")
        backend = Backend(user_id=OWNER_SLACK_ID)
        backend.auth_user_id = OWNER_SLACK_ID

        assert SlackDmRecorder(backend=backend).record_events([_api_owner_reply("340.2", "340.1")]) == 0
        assert not PendingChatInjection.objects.filter(slack_ts="340.2").exists()

    def test_api_post_in_closed_card_thread_is_not_recorded(self) -> None:
        card = open_card("341.1")
        card.apply_answer("Approve", resolved_via=DeferredQuestion.ResolvedVia.SLACK)
        backend = Backend(user_id=OWNER_SLACK_ID)

        assert SlackDmRecorder(backend=backend).record_events([_api_owner_reply("341.2", "341.1")]) == 0
        assert not PendingChatInjection.objects.filter(slack_ts="341.2").exists()

    def test_failed_thread_read_does_not_lose_a_direct_message_in_the_batch(self) -> None:
        open_card("342.2")
        backend = Backend(user_id=OWNER_SLACK_ID, read_error=True)
        failed = _api_owner_reply("342.3", "342.1")
        direct = {"ts": "342.4", "user": OWNER_SLACK_ID, "channel": CHANNEL, "text": "hello"}
        recorder = SlackDmRecorder(backend=backend)

        with self.assertLogs("teatree.loop.scanners.slack_dm_recorder", level="WARNING"):
            assert recorder.record_events([failed, direct]) == 1

        assert not PendingChatInjection.objects.filter(slack_ts="342.3").exists()
        assert PendingChatInjection.objects.filter(slack_ts="342.4").exists()
        backend.read_error = False
        backend.thread_replies["342.1"] = [{"ts": "342.1"}, {"ts": "342.2"}]
        assert recorder.record_events([failed]) == 1

    def test_api_app_post_without_configured_owner_is_not_recorded(self) -> None:
        card = open_card("340.1")
        backend = Backend(user_id="")
        event = {**_api_owner_reply("340.2", "340.1"), "user": "", "api_app_id": "A_OWNER_SCRIPT"}

        recorded = SlackDmRecorder(backend=backend).record_events([event])

        card.refresh_from_db()
        assert recorded == 0
        assert card.is_pending

    def test_api_app_post_in_internal_question_thread_is_not_recorded(self) -> None:
        DeferredQuestion.record("Internal state?", slack_channel=CHANNEL, slack_ts="350.1")
        backend = Backend(user_id=OWNER_SLACK_ID)
        event = {**_api_owner_reply("350.2", "350.1"), "api_app_id": "A_OWNER_SCRIPT"}

        recorded = SlackDmRecorder(backend=backend).record_events([event])

        assert recorded == 0

    def test_two_cards_in_one_thread_get_visible_choice_then_id_answer(self) -> None:
        first = open_card("400.2")
        second = open_card("400.3")
        backend = Backend(user_id=OWNER_SLACK_ID)
        backend.message_meta["400.4"] = {"ts": "400.4", "thread_ts": "400.1"}
        backend.thread_replies["400.1"] = [
            {"ts": "400.1"},
            {"ts": "400.2"},
            {"ts": "400.3"},
        ]
        first_reply = owner_event(backend, ts="400.4", root="400.1")
        assert first_reply is not None

        report = run_cycle(backend)

        first.refresh_from_db()
        second.refresh_from_db()
        first_reply.refresh_from_db()
        assert first.is_pending
        assert second.is_pending
        assert first_reply.answer_kind == PendingChatInjection.AnswerKind.ACK, report.errors
        assert any(f"#{first.pk}" in text and f"#{second.pk}" in text for _, _, text in backend.replies)

        owner_event(backend, ts="400.5", root="400.1", text=f"#{second.pk} approve")
        run_cycle(backend)
        first.refresh_from_db()
        second.refresh_from_db()
        assert first.is_pending
        assert second.answer_text == "Approve"

    def test_root_and_nested_card_in_one_thread_also_require_a_choice(self) -> None:
        root = open_card("450.1")
        nested = open_card("450.2")
        backend = Backend(user_id=OWNER_SLACK_ID)
        backend.message_meta["450.3"] = {"ts": "450.3", "thread_ts": "450.1"}
        backend.thread_replies["450.1"] = [{"ts": "450.1"}, {"ts": "450.2", "thread_ts": "450.1"}]
        reply = owner_event(backend, ts="450.3", root="450.1")
        assert reply is not None

        run_cycle(backend)

        root.refresh_from_db()
        nested.refresh_from_db()
        reply.refresh_from_db()
        assert root.is_pending
        assert nested.is_pending
        assert reply.answer_kind == PendingChatInjection.AnswerKind.ACK
        assert any(f"#{root.pk}" in text and f"#{nested.pk}" in text for _, _, text in backend.replies)

    def test_decision_log_names_the_root_and_member_keys(self) -> None:
        open_card("470.1")
        open_card("480.2")
        backend = Backend(user_id=OWNER_SLACK_ID)
        backend.thread_replies["480.1"] = [{"ts": "480.1"}, {"ts": "480.2", "thread_ts": "480.1"}]
        owner_event(backend, ts="470.2", root="470.1")
        owner_event(backend, ts="480.3", root="480.1")

        with self.assertLogs("teatree.loop.question_binding", level="INFO") as logs:
            run_cycle(backend)

        messages = " ".join(logs.output)
        assert "key=root" in messages
        assert "key=thread-member" in messages
        assert len(logs.output) == 2, "each reply is logged once with its decision"

    def test_a_closed_card_thread_reply_is_delegated_without_binding_a_decoy(self) -> None:
        closed = open_card("500.1")
        closed.apply_answer("Yes", resolved_via="local")
        decoy = open_card("510.1")
        backend = Backend(user_id=OWNER_SLACK_ID)
        backend.message_meta["500.2"] = {"ts": "500.2", "thread_ts": "500.1"}
        backend.thread_replies["500.1"] = [{"ts": "500.1"}]
        reply = owner_event(backend, ts="500.2", root="500.1")
        assert reply is not None

        run_cycle(backend)

        decoy.refresh_from_db()
        reply.refresh_from_db()
        assert decoy.is_pending
        assert reply.answer_kind == PendingChatInjection.AnswerKind.DELEGATED
        assert not any(ts == "500.2" for _, ts, _text in backend.replies)

    def test_unrelated_thread_keeps_ordinary_routing_and_does_not_bind_decoy(self) -> None:
        decoy = open_card("900.1")
        other_channel = DeferredQuestion.record(
            "Other channel card?", slack_channel="D2", slack_ts="800.1", card=OWNER_CARD
        )
        backend = Backend(user_id=OWNER_SLACK_ID)
        backend.thread_replies["800.1"] = [{"ts": "800.1"}]
        backend.message_meta["900.2"] = {"ts": "900.2", "thread_ts": "800.1"}
        reply = owner_event(backend, ts="900.2", root="800.1", text="Please check the build")
        assert reply is not None

        with self.assertLogs("teatree.loop.question_binding", level="INFO") as logs:
            report = run_cycle(backend)

        decoy.refresh_from_db()
        other_channel.refresh_from_db()
        assert decoy.is_pending
        assert other_channel.is_pending
        assert report.answered_question == 0
        assert "no pending card in this thread" in " ".join(logs.output)
        assert not any("card" in text.lower() for _, _, text in backend.replies)

    def test_thread_read_failure_retries_without_claiming(self) -> None:
        card = open_card("600.2")
        backend = Backend(user_id=OWNER_SLACK_ID, read_error=True)
        reply = owner_event(backend, ts="600.3", root="600.1")
        assert reply is not None

        with self.assertLogs("teatree.loop.slack_answer.cycle", level="WARNING") as logs:
            report = run_cycle(backend)

        reply.refresh_from_db()
        card.refresh_from_db()
        assert report.errors == 1
        assert reply.loop_replied_at is None
        assert card.is_pending
        assert "Slack read refused" in " ".join(logs.output)

    def test_an_unregistered_reply_leaves_the_card_pending_and_is_refused_once(self) -> None:
        card = open_card("700.1")
        backend = Backend(user_id=OWNER_SLACK_ID)
        owner_event(backend, ts="700.2", root="700.1", sender=Sender(user="U_OTHER"))

        run_cycle(backend)

        card.refresh_from_db()
        assert card.is_pending
        assert backend.reactions == []
        assert [text for _channel, _ts, text in backend.replies] == [UNKNOWN_ASKER_REFUSAL]

    def test_api_app_post_in_unrelated_thread_stays_filtered_and_leaves_card_pending(self) -> None:
        card = open_card("800.1")
        backend = Backend(user_id=OWNER_SLACK_ID)
        raw = {**_api_owner_reply("800.2", "799.1"), "api_app_id": "A_APP"}
        with self.assertLogs("teatree.loop.scanners.slack_dm_recorder", level="INFO") as logs:
            recorded = SlackDmRecorder(backend=backend).record_events([raw])

        report = run_cycle(backend)

        card.refresh_from_db()
        assert recorded == 0
        assert report.processed == 0
        assert card.is_pending
        assert not PendingChatInjection.objects.filter(slack_ts="800.2").exists()
        assert "posted through an app token" in " ".join(logs.output)

    def test_action_card_thread_discussion_starts_the_coordinator(self) -> None:
        card = action_card("850.1")
        backend = Backend(user_id=OWNER_SLACK_ID)
        backend.message_meta["850.2"] = {"ts": "850.2", "thread_ts": "850.1"}
        reply = owner_event(backend, ts="850.2", root="850.1", text="Accept")
        assert reply is not None

        run_cycle(backend)

        card.refresh_from_db()
        reply.refresh_from_db()
        assert_one_coordinator_task(card, ["850.2"])
        assert card.is_pending
        assert reply.answer_kind == PendingChatInjection.AnswerKind.DELEGATED
        assert backend.replies == []

    def test_a_reply_naming_a_closed_card_is_delegated_and_binds_no_other_card(self) -> None:
        pending = open_card("700.1")
        closed = open_card("700.2")
        closed.apply_answer("Decline", resolved_via=DeferredQuestion.ResolvedVia.SLACK)
        backend = Backend(user_id=OWNER_SLACK_ID)
        backend.message_meta["700.3"] = {"ts": "700.3", "thread_ts": "700.1"}
        backend.thread_replies["700.1"] = [{"ts": "700.1"}, {"ts": "700.2", "thread_ts": "700.1"}]
        reply = owner_event(backend, ts="700.3", root="700.1", text=f"#{closed.pk} approve")
        assert reply is not None

        run_cycle(backend)

        pending.refresh_from_db()
        reply.refresh_from_db()
        assert pending.is_pending
        assert reply.answer_kind == PendingChatInjection.AnswerKind.DELEGATED
        assert not any("no longer" in text.lower() for _, _, text in backend.replies)

    def test_question_text_with_two_pending_cards_is_left_to_the_ordinary_route(self) -> None:
        first = open_card("750.2")
        second = open_card("750.3")
        backend = Backend(user_id=OWNER_SLACK_ID)
        backend.thread_replies["750.1"] = [{"ts": "750.1"}, {"ts": "750.2"}, {"ts": "750.3"}]
        reply = owner_event(backend, ts="750.4", root="750.1", text="What does each option change?")
        assert reply is not None

        with self.assertLogs("teatree.loop.question_binding", level="INFO") as logs:
            run_cycle(backend)

        first.refresh_from_db()
        second.refresh_from_db()
        reply.refresh_from_db()
        assert first.is_pending
        assert second.is_pending
        assert reply.answer_kind != PendingChatInjection.AnswerKind.ACK
        assert not any("Start your reply" in text for _, _, text in backend.replies)
        assert "the text reads as a question" in " ".join(logs.output)
        assert "no pending card in this thread" not in " ".join(logs.output)
