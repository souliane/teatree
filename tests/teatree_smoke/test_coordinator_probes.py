"""The coordinator checks: a sender the factory does not know starts nothing, and the coordinator's signals are quiet."""

from unittest.mock import patch

from django.test import TestCase

from teatree.core.factory.health_signal import HealthSignal, SignalCollection
from teatree.core.models import PendingChatInjection, Task, Ticket
from teatree.core.models.known_issue import KnownIssue
from teatree.loop.owner_identity import AskerLevel
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.smoke.connector_probes import WORKER_CHECKS
from teatree.smoke.coordinator_probes import coordinator_is_answering, unknown_sender_is_refused
from teatree.smoke.smoke_blockers import match
from teatree.smoke.smoke_rubric import BLOCKED, FAILED, WORKED
from teatree.smoke.worker_probes import RunContext

_ADMIN = "the-admin"


class FakeChat:
    user_id = _ADMIN

    def __init__(self) -> None:
        self.reactions: list[str] = []

    def react(self, *, channel: str, ts: str, emoji: str) -> dict[str, object]:
        del channel, ts
        self.reactions.append(emoji)
        return {"ok": True}


class CoordinatorProbeCase(TestCase):
    def setUp(self) -> None:
        ticket = Ticket.objects.create(overlay=FACTORY_OVERLAY, role=Ticket.Role.AUTHOR, issue_url="https://x.test/1")
        self.context = RunContext(ticket, {"admin_channel": "admin-chan"})
        self.chat = FakeChat()
        patcher = patch("teatree.smoke.coordinator_probes.messaging_from_overlay", return_value=self.chat)
        self.backend = patcher.start()
        self.addCleanup(patcher.stop)


class TestTheLevelCheck(CoordinatorProbeCase):
    def test_a_sender_the_factory_does_not_know_starts_no_task_and_stores_nothing(self) -> None:
        answer = WORKER_CHECKS["coord-level"](self.context)

        assert (answer.result, answer.evidence) == (WORKED, "0 tasks started, 0 messages taken for an unknown sender")
        assert not Task.objects.exists()
        assert not PendingChatInjection.objects.exists()
        assert self.chat.reactions == []

    def test_a_route_that_lets_the_sender_through_fails_the_check_and_leaves_nothing_behind(self) -> None:
        with patch("teatree.loop.slack_answer.coordinator_route.asker_level", return_value=AskerLevel.ADMIN):
            answer = unknown_sender_is_refused(self.context)

        assert answer.result == FAILED
        assert match(answer.evidence).key == "coordinator-level-open"
        assert not Task.objects.exists()
        assert not PendingChatInjection.objects.exists()

    def test_no_chat_connector_is_blocked(self) -> None:
        self.backend.return_value = None

        assert unknown_sender_is_refused(self.context).result == BLOCKED


class TestTheCoordinatorsSignals(CoordinatorProbeCase):
    def test_a_quiet_coordinator_works(self) -> None:
        answer = WORKER_CHECKS["coord-down"](self.context)

        assert (answer.result, answer.evidence) == (WORKED, "unanswered 0, parked 0")

    def test_an_unanswered_admin_message_fails_with_its_count(self) -> None:
        late = HealthSignal(
            fingerprint="coordinator:owner-message-unanswered",
            severity=KnownIssue.Severity.WARNING,
            kind="coordinator_latency",
            summary="owner messages with no confirmed reply after 120 s: 2",
        )

        with patch("teatree.smoke.coordinator_probes.coordinator_signals", return_value=SignalCollection((late,))):
            answer = coordinator_is_answering(self.context)

        assert answer.result == FAILED
        assert answer.evidence.endswith("no confirmed reply after 120 s: 2")
        assert match(answer.evidence).key == "coordinator-not-answering"

    def test_readings_that_could_not_be_read_are_blocked_never_worked(self) -> None:
        unread = SignalCollection((), ("coordinator",))

        with patch("teatree.smoke.coordinator_probes.coordinator_signals", return_value=unread):
            assert coordinator_is_answering(self.context).result == BLOCKED
