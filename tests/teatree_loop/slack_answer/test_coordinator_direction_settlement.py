from unittest.mock import Mock, patch

from django.test import TestCase

from teatree.agents.live_client import LiveDeliveryUnknownError
from teatree.core.models import SessionCommand, Task
from teatree.core.models.thread_binding import slack_command_id
from teatree.loop.owner_identity import AskerLevel
from teatree.loop.slack_answer import coordinator_route
from teatree.loop.slack_answer.orchestration import WorkOrigin
from tests.factories import TaskFactory


class TestUnconfirmedCoordinatorDirection(TestCase):
    def test_an_unconfirmed_turn_never_starts_a_second_coordinator(self) -> None:
        task = TaskFactory(phase="coordinating", status=Task.Status.CLAIMED)
        origin = WorkOrigin(
            overlay="",
            channel="D1",
            slack_ts="101.0",
            thread_root="100.0",
            coalesced_ts=(),
            text="Continue",
            level=AskerLevel.ADMIN,
        )
        client = Mock()
        client.steer.side_effect = LiveDeliveryUnknownError
        taker = Mock(client=client, facts={"state": "busy"}, task=task, ticket_id=task.ticket_id, in_its_thread=True)

        with patch.object(coordinator_route, "_resident_that_takes", return_value=taker):
            assert coordinator_route.hand_or_start_coordinator(origin) == task
            assert coordinator_route.hand_or_start_coordinator(origin) == task

        assert client.steer.call_count == 1

    def test_a_lost_reply_keeps_the_workers_reservation_through_the_next_poll(self) -> None:
        task = TaskFactory(phase="coordinating", status=Task.Status.CLAIMED)
        origin = WorkOrigin(
            overlay="", channel="D1", slack_ts="101.0", thread_root="100.0", coalesced_ts=(), text="Continue"
        )
        key = slack_command_id(origin.overlay, origin.channel, origin.slack_ts)
        deliveries: list[str] = []

        def lost_reply(task_pk: int, text: str, *, command_id: str, wait: float) -> None:
            if SessionCommand.reserve(task, text, command_id, "steer", queued=False) is None:
                deliveries.append(command_id)
            raise LiveDeliveryUnknownError

        client = Mock()
        client.steer.side_effect = lost_reply
        taker = Mock(client=client, facts={"state": "busy"}, task=task, ticket_id=task.ticket_id, in_its_thread=True)
        with patch.object(coordinator_route, "_resident_that_takes", return_value=taker):
            coordinator_route.hand_to_the_live_coordinator(origin)
            coordinator_route.hand_to_the_live_coordinator(origin)

        assert deliveries == [key]
        assert SessionCommand.objects.filter(
            command_id=key, delivery_reserved=True, outcome="unknown_delivery"
        ).exists()
