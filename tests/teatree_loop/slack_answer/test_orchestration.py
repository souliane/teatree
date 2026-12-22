"""The factory row hosts only the admins' coordinator, and a conversation continues only at its own asker level."""

import pytest

from teatree.core.modelkit.phases import COORDINATING_PHASE
from teatree.core.models import DmContext, PendingChatInjection, Session, Task, ThreadBinding, Ticket
from teatree.loop.slack_answer.coordinator_route import start_coordinator_task
from teatree.loop.slack_answer.cycle import run_slack_answer_cycle
from teatree.loop.slack_answer.orchestration import WorkOrigin
from teatree.types import AskerLevel
from teatree.utils.standing_conversation import factory_row_anchor, is_factory_row_anchor, standing_conversation_anchor
from tests._owner_channel import OWNER_SLACK_ID, register_slack_person
from tests.teatree_loop.slack_answer.test_coordinator_route import RecordingBackend

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db

COLLEAGUE = "U_COLLEAGUE"
_FACTORY_ROW = factory_row_anchor(overlay="", phase=COORDINATING_PHASE)


def _origin(ts: str, *, level: AskerLevel, sender: str, channel: str = "D1", thread: str = "") -> WorkOrigin:
    return WorkOrigin(
        overlay="",
        channel=channel,
        slack_ts=ts,
        coalesced_ts=(ts,),
        text=f"said at {ts}",
        thread_root=thread,
        sender_id=sender,
        level=level,
    )


class TestTheFactoryRowHostsOnlyTheAdminsCoordinator:
    def test_a_colleague_replying_in_a_thread_bound_to_the_factory_row_gets_a_row_of_their_own(self) -> None:
        register_slack_person(COLLEAGUE, superuser=False)
        admins = start_coordinator_task(_origin("100.0", level=AskerLevel.ADMIN, sender=OWNER_SLACK_ID), said="a")
        assert ThreadBinding.objects.get(channel="D1", thread_ts="100.0").ticket_id == admins.ticket_id
        Task.objects.filter(pk=admins.pk).update(status=Task.Status.COMPLETED)
        PendingChatInjection.record(
            channel="D1",
            slack_ts="101.0",
            text="and for me?",
            overlay="",
            context=DmContext(user_id=COLLEAGUE, thread_ts="100.0"),
        )

        run_slack_answer_cycle(messaging_resolver=lambda _overlay: RecordingBackend())

        theirs = Task.objects.exclude(pk=admins.pk).get()
        assert theirs.slack_answer_context()["asker_level"] == AskerLevel.COLLEAGUE
        assert not is_factory_row_anchor(theirs.ticket.issue_url)
        assert theirs.ticket.requested_by == f"slack:{COLLEAGUE}"
        assert Ticket.objects.get(issue_url=_FACTORY_ROW).requested_by == ""

    def test_its_anchor_key_is_one_no_sender_id_spells_not_even_an_empty_one(self) -> None:
        empty_sender = standing_conversation_anchor(overlay="", phase=COORDINATING_PHASE, requester="")

        task = start_coordinator_task(_origin("100.0", level=AskerLevel.UNKNOWN, sender=""), said="who?")

        assert empty_sender != _FACTORY_ROW
        assert not is_factory_row_anchor(empty_sender)
        assert task.ticket.issue_url == empty_sender

    def test_an_admin_never_stamps_a_requester_on_it(self) -> None:
        for ts, sender in (("100.0", OWNER_SLACK_ID), ("200.0", "U_SECOND")):
            Task.objects.update(status=Task.Status.COMPLETED)
            start_coordinator_task(_origin(ts, level=AskerLevel.ADMIN, sender=sender, channel=f"D{ts}"), said=ts)

        assert Ticket.objects.get(issue_url=_FACTORY_ROW).requested_by == ""


class TestAConversationContinuesOnlyAtItsOwnAskerLevel:
    def test_a_colleague_never_continues_an_admin_conversation_on_a_row_they_share(self) -> None:
        legacy = Ticket.objects.create(overlay="", issue_url="https://forge.example/team/repo/-/issues/7")
        ThreadBinding.bind(ticket=legacy, channel="C1", thread_ts="50.0")
        admin_task = Task.objects.create(
            ticket=legacy,
            session=Session.objects.create(ticket=legacy, overlay=""),
            phase=COORDINATING_PHASE,
            status=Task.Status.COMPLETED,
            slack_origin={"channel": "C1", "slack_ts": "50.0", "asker_level": "admin"},
        )

        theirs = start_coordinator_task(
            _origin("51.0", level=AskerLevel.COLLEAGUE, sender=COLLEAGUE, channel="C1", thread="50.0"), said="hm"
        )

        assert theirs.ticket_id == legacy.pk
        assert theirs.parent_task_id is None
        assert theirs.parent_task_id != admin_task.pk
        assert theirs.session_continuation == Task.SessionContinuation.FRESH

    def test_the_admins_coordinator_continues_its_own_conversation(self) -> None:
        first = start_coordinator_task(_origin("100.0", level=AskerLevel.ADMIN, sender=OWNER_SLACK_ID), said="a")
        Task.objects.filter(pk=first.pk).update(status=Task.Status.COMPLETED)

        second = start_coordinator_task(
            _origin("200.0", level=AskerLevel.ADMIN, sender="U_SECOND", channel="D2"), said="b"
        )

        assert (second.parent_task_id, second.session_continuation) == (first.pk, Task.SessionContinuation.PARENT)
