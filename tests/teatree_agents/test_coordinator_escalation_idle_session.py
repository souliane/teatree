"""A request reaches an idle open coordinating session as a new turn, and the session's reply settles it."""

import asyncio
import tempfile
from pathlib import Path
from unittest import mock

from asgiref.sync import async_to_sync
from django.test import TestCase

from teatree.agents import live_mailbox, reactive_envelope_recorders
from teatree.agents.coordinator_escalation import EscalationReceipt, escalate
from teatree.agents.live_control import LiveTask, RejectCode, SteerRejectedError
from teatree.agents.live_mailbox import LiveMailboxBroker
from teatree.agents.live_mailbox_client import MailboxClient
from teatree.agents.live_registry import LiveSessionRegistry
from teatree.agents.reactive_envelope_recorders import record_reactive_envelopes
from teatree.agents.runner_stream import StreamCapture
from teatree.core.answering.coordinator_actions import PeerReceipt
from teatree.core.answering.escalation import open_request
from teatree.core.models import DeferredQuestion, Session, Task, ThreadBinding, Ticket
from teatree.types import RawAPIDict
from teatree.utils.standing_conversation import standing_conversation_anchor
from tests.factories import SessionFactory, TaskFactory
from tests.teatree_agents._sdk_fake import result_message

_WORK_URL = "https://github.com/souliane/teatree/issues/4084"
_MESSAGE = "Should the migration run before or after the backfill"
_REPLY = "Run the backfill first."
_CHANNEL = "D-admin"


class _Backend:
    def post_reply(self, *, channel: str, ts: str, text: str) -> RawAPIDict:
        return {"ok": True}


class _IdleSession:
    def __init__(self) -> None:
        self.prompts: list[str] = []

    async def follow_up(self, prompt: str) -> None:
        self.prompts.append(prompt)

    async def steer(self, text: str, *, input_id: str, wait: float) -> None:
        raise SteerRejectedError(RejectCode.TURN_ENDED)

    async def interrupt(self) -> None:
        return None


def _live(task: Task) -> LiveTask:
    return LiveTask(pk=task.pk, ticket=task.ticket_id, phase=task.phase, harness="claude_sdk", model="m")


class TestARequestReachesAnIdleCoordinatingSessionAndItsReplySettlesIt(TestCase):
    def setUp(self) -> None:
        self.sent: list[tuple[int, str]] = []
        work = Ticket.objects.create(
            overlay="t3-teatree",
            issue_url=_WORK_URL,
            short_description="Fix rounding",
            state=Ticket.State.WORK_STARTED,
        )
        self.asker = TaskFactory.create(
            ticket=work,
            session=SessionFactory.create(ticket=work, agent_id="planning"),
            phase="planning",
            status=Task.Status.CLAIMED,
        )
        standing = Ticket.objects.create(
            issue_url=standing_conversation_anchor(overlay="t3-teatree", phase="coordinating", requester="U-ADMIN"),
            overlay="t3-teatree",
            short_description="the conversation",
            extra={
                "slack_answer": {"channel": _CHANNEL, "slack_ts": "1.0", "question": "status?", "asker_level": "admin"}
            },
        )
        ThreadBinding.bind(ticket=standing, channel=_CHANNEL, thread_ts="1.0")
        self.coordinator = Task.objects.create(
            ticket=standing,
            session=Session.objects.create(ticket=standing, overlay="t3-teatree", agent_id="coordinating"),
            phase="coordinating",
            status=Task.Status.CLAIMED,
        )

    def _accepting(self, ticket: Ticket, text: str, _key: str) -> PeerReceipt:
        self.sent.append((ticket.pk, text))
        return PeerReceipt(accepted=True, detail="")

    def test_the_request_starts_a_turn_and_the_accepted_message_peer_closes_it(self) -> None:
        registry = LiveSessionRegistry()
        session = _IdleSession()
        coordinating = _live(self.coordinator)

        with (
            mock.patch("teatree.core.backend_factory.messaging_from_overlay", return_value=_Backend()),
            tempfile.TemporaryDirectory(prefix="t3-idle-", dir="/tmp") as directory,
            LiveMailboxBroker(runtime_dir=Path(directory), registry=lambda: registry) as broker,
            mock.patch.object(live_mailbox, "shared_broker", return_value=broker),
        ):
            asking = broker.register(
                room=str(self.asker.ticket_id), harness="pydantic_ai", label="planning task", task=_live(self.asker)
            )
            broker.register(
                room=str(self.coordinator.ticket_id), harness="claude_sdk", label="coordinating task", task=coordinating
            )

            async def ask() -> EscalationReceipt:
                capture = StreamCapture()
                capture.observe(result_message())
                async with registry.attach(coordinating, capture) as controller:
                    controller.bind(session)
                    window = controller.begin_idle()

                    async def accept() -> None:
                        follow_up = await controller.wait_idle(window, 20)
                        assert follow_up is not None
                        await session.follow_up(follow_up.prompt)
                        follow_up.started.set_result(None)

                    accepting = asyncio.create_task(accept())
                    client = MailboxClient(asking.socket_path, asking.token)
                    receipt = await escalate(client, kind="internal", message=_MESSAGE)
                    await accepting
                    return receipt

            receipt = async_to_sync(ask)()
            request = DeferredQuestion.objects.get(pk=receipt["request_id"])
            turn_started = (receipt["delivery"], len(session.prompts), _MESSAGE in "".join(session.prompts))

            result = {
                "answer": {"text": "Replied."},
                "actions": [{"kind": "message_peer", "ticket": _WORK_URL, "text": _REPLY}],
            }
            with mock.patch.object(reactive_envelope_recorders, "send_to_ticket_peer", self._accepting):
                record_reactive_envelopes(self.coordinator, result, phase="coordinating")

        assert turn_started == ("peer", 1, True)
        assert self.sent == [(self.asker.ticket_id, _REPLY)]
        request.refresh_from_db()
        assert not request.is_pending
        assert open_request(self.asker.ticket_id) is None
