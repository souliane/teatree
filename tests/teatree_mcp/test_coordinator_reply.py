"""The coordinator_reply tool through the real MCP server and a real mailbox broker: one poster, once per message."""

import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest
from asgiref.sync import async_to_sync
from django.test import TransactionTestCase
from mcp.server.mcpserver.exceptions import ToolError

from teatree.agents.live_mailbox import LiveMailboxBroker, MailboxIdentity
from teatree.agents.live_registry import LiveSessionRegistry
from teatree.agents.owner_answer import post_owner_answer
from teatree.core.models import PendingChatInjection, SessionCommand, Task
from teatree.core.models.thread_binding import slack_command_id
from teatree.mcp.server import build_server
from teatree.types import RawAPIDict
from tests._escalation_peers import live_task_of
from tests.factories import SessionFactory, TaskFactory, TicketFactory
from tests.teatree_mcp._call_tool_result import payloads

CHANNEL = "C0ADMIN"
MESSAGE_TS = "1795000000.000100"
CARD_ROOT_TS = "1794999990.000050"


class _Backend:
    def __init__(self) -> None:
        self.replies: list[tuple[str, str, str]] = []

    def post_reply(self, *, channel: str, ts: str, text: str) -> RawAPIDict:
        self.replies.append((channel, ts, text))
        return {"ok": True, "ts": f"1795000099.{len(self.replies):06d}"}


def _running(phase: str, **slack_origin: object) -> Task:
    ticket = TicketFactory.create()
    return TaskFactory.create(
        ticket=ticket,
        session=SessionFactory.create(ticket=ticket, agent_id=phase),
        phase=phase,
        status=Task.Status.CLAIMED,
        slack_origin=slack_origin,
    )


class TestTheCoordinatorReplyToolOverTheMcpServer(TransactionTestCase):
    def setUp(self) -> None:
        registry = LiveSessionRegistry()
        runtime = self.enterContext(tempfile.TemporaryDirectory())
        self.broker = self.enterContext(LiveMailboxBroker(runtime_dir=Path(runtime), registry=lambda: registry))
        self.backend = _Backend()
        self.enterContext(patch("teatree.core.backend_factory.messaging_from_overlay", return_value=self.backend))

    def _identity(self, task: Task) -> MailboxIdentity:
        return self.broker.register(
            room=str(task.ticket_id),
            harness="claude_sdk",
            label=f"{task.phase} task {task.pk}",
            task=live_task_of(task),
        )

    def _reply(
        self, task: Task, text: str = "It is merged.", *, channel: str = CHANNEL, message_ts: str = MESSAGE_TS
    ) -> dict[str, object]:
        with patch("teatree.mcp.server.get_all_overlays", return_value={}):
            server = build_server()
        with patch.dict("os.environ", self._identity(task).mcp_env()):
            return payloads(
                async_to_sync(server.call_tool)(
                    "coordinator_reply", {"channel": channel, "message_ts": message_ts, "text": text}
                )
            )[0]

    def test_the_admins_coordinator_answers_in_the_thread_of_the_message_it_names(self) -> None:
        task = _running("coordinating", asker_level="admin", channel=CHANNEL, slack_ts=MESSAGE_TS)

        result = self._reply(task)

        assert result == {"posted": True, "message_ts": MESSAGE_TS}
        assert self.backend.replies == [(CHANNEL, MESSAGE_TS, "It is merged.")]

    def test_a_second_call_for_the_same_message_posts_nothing(self) -> None:
        task = _running("coordinating", asker_level="admin", channel=CHANNEL, slack_ts=MESSAGE_TS)
        PendingChatInjection.objects.create(
            overlay=task.ticket.overlay, channel=CHANNEL, slack_ts=MESSAGE_TS, text="is it merged?", user_id="U0ADMIN"
        )

        self._reply(task)
        again = self._reply(task, "It is merged, really.")

        assert again == {"posted": True, "message_ts": MESSAGE_TS}
        assert len(self.backend.replies) == 1

    def test_a_second_call_for_a_message_no_inbound_row_records_posts_nothing_even_with_other_words(self) -> None:
        task = _running("coordinating", asker_level="admin", channel=CHANNEL, slack_ts=MESSAGE_TS)
        assert not PendingChatInjection.objects.filter(slack_ts=MESSAGE_TS).exists()

        self._reply(task)
        again = self._reply(task, "It is merged, really.")

        assert again == {"posted": True, "message_ts": MESSAGE_TS}
        assert self.backend.replies == [(CHANNEL, MESSAGE_TS, "It is merged.")]

    def test_two_messages_the_coordinator_was_given_are_each_answered_once(self) -> None:
        task = _running("coordinating", asker_level="admin", channel=CHANNEL, slack_ts=MESSAGE_TS)
        other_ts = "1795000007.000700"
        SessionCommand.objects.create(
            command_id=slack_command_id(task.ticket.overlay, CHANNEL, other_ts),
            ticket=task.ticket,
            task=task,
            text="and the other one?",
            outcome="accepted_new_turn",
        )

        self._reply(task, "First.")
        self._reply(task, "Second.", message_ts=other_ts)

        assert [reply[1:] for reply in self.backend.replies] == [(MESSAGE_TS, "First."), (other_ts, "Second.")]

    def test_a_message_the_coordinator_was_never_given_is_refused_and_posts_nothing(self) -> None:
        task = _running("coordinating", asker_level="admin", channel=CHANNEL, slack_ts=MESSAGE_TS)

        for channel, message_ts in (("C0COLLEAGUES", MESSAGE_TS), (CHANNEL, "1795000005.000500")):
            with (
                self.subTest(channel=channel, message_ts=message_ts),
                pytest.raises(ToolError, match="was not given to this coordinator"),
            ):
                self._reply(task, channel=channel, message_ts=message_ts)

        assert self.backend.replies == []

    def test_a_card_thread_root_is_where_the_answer_goes_not_a_message_the_coordinator_was_given(self) -> None:
        task = _running(
            "coordinating", asker_level="admin", channel=CHANNEL, slack_ts=CARD_ROOT_TS, coalesced_ts=[MESSAGE_TS]
        )

        with pytest.raises(ToolError, match="was not given to this coordinator"):
            self._reply(task, message_ts=CARD_ROOT_TS)

        assert self.backend.replies == []

    def test_a_tool_reply_to_the_owners_message_in_a_card_thread_leaves_the_turn_end_nothing_to_post(self) -> None:
        task = _running(
            "coordinating", asker_level="admin", channel=CHANNEL, slack_ts=CARD_ROOT_TS, coalesced_ts=[MESSAGE_TS]
        )
        PendingChatInjection.objects.create(
            overlay=task.ticket.overlay, channel=CHANNEL, slack_ts=MESSAGE_TS, text="is it merged?", user_id="U0ADMIN"
        )

        self._reply(task, message_ts=MESSAGE_TS)
        turn_end_sent = post_owner_answer(task, "It is merged, as asked.")

        assert turn_end_sent is True
        assert [reply[1:] for reply in self.backend.replies] == [(MESSAGE_TS, "It is merged.")]

    def test_a_message_delivered_to_the_coordinator_from_another_channel_is_answered_there(self) -> None:
        task = _running("coordinating", asker_level="admin", channel=CHANNEL, slack_ts=MESSAGE_TS)
        other, other_ts = "C0OTHERADMIN", "1795000007.000700"
        SessionCommand.objects.create(
            command_id=slack_command_id(task.ticket.overlay, other, other_ts),
            ticket=task.ticket,
            task=task,
            text="status of the merge train?",
            outcome="accepted_new_turn",
        )

        result = self._reply(task, "Green.", channel=other, message_ts=other_ts)

        assert result == {"posted": True, "message_ts": other_ts}
        assert self.backend.replies == [(other, other_ts, "Green.")]

    def test_a_task_that_is_not_the_admins_coordinator_is_refused_and_posts_nothing(self) -> None:
        for task in (
            _running("planning"),
            _running("coordinating", asker_level="colleague", channel=CHANNEL, slack_ts=MESSAGE_TS),
        ):
            with pytest.raises(ToolError, match="only the admins' coordinator answers"):
                self._reply(task)

        assert self.backend.replies == []

    def test_a_failed_post_comes_back_as_a_tool_error_not_a_silent_success(self) -> None:
        task = _running("coordinating", asker_level="admin", channel=CHANNEL, slack_ts=MESSAGE_TS)

        with (
            patch.object(self.backend, "post_reply", return_value={"ok": False, "error": "channel_not_found"}),
            pytest.raises(ToolError, match="was not posted"),
        ):
            self._reply(task)
