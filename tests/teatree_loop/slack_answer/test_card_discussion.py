"""A free-text card reply reaches the responsible agent on the direct mailbox."""

# test-path: cross-cutting

import asyncio
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock, patch

from django.test import TestCase

from teatree.agents import live_mailbox
from teatree.agents.live_mailbox_client import MailboxClient
from teatree.core.answering.escalation import record_request
from teatree.core.modelkit.escalation_kinds import INTERNAL_KIND
from teatree.core.models import (
    DeferredQuestion,
    PendingChatInjection,
    Session,
    SessionCommand,
    Task,
    ThreadBinding,
    Ticket,
)
from teatree.loop.slack_answer.coordinator_keeper import keep_the_coordinator
from teatree.utils.url_slug import slack_conversation_anchor
from tests._owner_channel import OWNER_CARD, OWNER_SLACK_ID
from tests._thread_card_kit import Backend, action_card, open_card, owner_event, run_cycle
from tests.factories import planned_ticket


class TestCardDiscussion(TestCase):
    def test_twelve_stuck_replies_rotate_to_their_responsible_agent(self) -> None:
        ticket = planned_ticket(issue_url="https://github.com/acme/widgets/issues/42")
        session = Session.objects.create(ticket=ticket)
        absent = planned_ticket(issue_url="https://github.com/acme/widgets/issues/43")
        absent_session = Session.objects.create(ticket=absent)
        backend = Backend(user_id=OWNER_SLACK_ID)
        replies: list[PendingChatInjection] = []
        for index in range(12):
            root = f"{900 + index}.1"
            timestamp = f"{900 + index}.2"
            card = open_card(root)
            card.task_session = session if index >= 10 else absent_session
            card.save(update_fields=["task_session"])
            backend.message_meta[timestamp] = {"ts": timestamp, "thread_ts": root}
            reply = owner_event(backend, ts=timestamp, root=root, text="Show me the rule")
            assert reply is not None
            replies.append(reply)

        with (
            tempfile.TemporaryDirectory(prefix="t3-card-", dir="/tmp") as directory,
            live_mailbox.LiveMailboxBroker(runtime_dir=Path(directory)) as broker,
            patch.object(live_mailbox, "shared_broker", return_value=broker),
        ):
            run_cycle(backend)
            run_cycle(backend)
            assert backend.replies == []
            peer = broker.register(room=str(ticket.pk), harness="claude_sdk", label="coding task 42")
            run_cycle(backend)
            delivered = asyncio.run(MailboxClient(peer.socket_path, peer.token).inbox())["messages"]
            assert len(delivered) == 2
            run_cycle(backend)
            assert len(asyncio.run(MailboxClient(peer.socket_path, peer.token).inbox())["messages"]) == 2

        for reply in replies[-2:]:
            reply.refresh_from_db()
            assert reply.answer_kind == PendingChatInjection.AnswerKind.DELEGATED
        assert backend.replies == []

    def _reply_with_peer(self, *, action: bool = False) -> tuple[str, DeferredQuestion, PendingChatInjection, Backend]:
        with (
            tempfile.TemporaryDirectory(prefix="t3-card-", dir="/tmp") as directory,
            live_mailbox.LiveMailboxBroker(runtime_dir=Path(directory)) as broker,
        ):
            card = action_card("335.1") if action else open_card("335.1")
            ticket = planned_ticket(issue_url="https://github.com/acme/widgets/issues/42")
            task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")
            card.parked_task = task
            card.save(update_fields=["parked_task"])
            peer = broker.register(room=str(ticket.pk), harness="claude_sdk", label=f"coding task {task.pk}")
            backend = Backend(user_id=OWNER_SLACK_ID)
            backend.message_meta["335.2"] = {"ts": "335.2", "thread_ts": "335.1"}
            reply = owner_event(backend, ts="335.2", root="335.1", text="Show me the rule")
            assert reply is not None
            with ThreadPoolExecutor(max_workers=1) as executor:
                received = executor.submit(
                    lambda: asyncio.run(MailboxClient(peer.socket_path, peer.token).wait(timeout_seconds=3))
                )
                with patch.object(live_mailbox, "shared_broker", return_value=broker):
                    run_cycle(backend)
                page = received.result(timeout=5)
            card.refresh_from_db()
            reply.refresh_from_db()
            return page["messages"][0]["text"], card, reply, backend

    def _reply_nobody_is_responsible_for(
        self, card: DeferredQuestion, *, cycles: int = 1
    ) -> tuple[str, list[dict[str, object]], PendingChatInjection, Backend, Task]:
        """A no-ticket card reply with an attended peer connected and the live resident idle."""
        resident = keep_the_coordinator("")
        assert resident is not None
        Task.objects.filter(pk=resident.pk).update(status=Task.Status.CLAIMED)
        client = MagicMock(unreachable={})
        client.sessions.return_value = [{"task": resident.pk, "ticket": resident.ticket_id, "state": "idle"}]
        client.follow_up.return_value = {"outcome": "accepted_new_turn", "code": None, "accepted_at": "now"}
        root = card.slack_ts
        timestamp = f"{root.split('.')[0]}.2"
        backend = Backend(user_id=OWNER_SLACK_ID)
        backend.message_meta[timestamp] = {"ts": timestamp, "thread_ts": root}
        reply = owner_event(backend, ts=timestamp, root=root, text="Show me the rule")
        assert reply is not None
        with (
            tempfile.TemporaryDirectory(prefix="t3-card-", dir="/tmp") as directory,
            live_mailbox.LiveMailboxBroker(runtime_dir=Path(directory)) as broker,
        ):
            attended = broker.register(room="", harness=live_mailbox.OPERATOR_HARNESS, label="attended")
            with (
                patch.object(live_mailbox, "shared_broker", return_value=broker),
                patch("teatree.loop.slack_answer.coordinator_route.LiveClient", return_value=client),
            ):
                for _ in range(cycles):
                    run_cycle(backend)
            attended_inbox = asyncio.run(MailboxClient(attended.socket_path, attended.token).inbox())["messages"]
        assert client.follow_up.call_count == 1
        (task_pk, sent), _kwargs = client.follow_up.call_args
        assert task_pk == resident.pk
        reply.refresh_from_db()
        return sent, attended_inbox, reply, backend, resident

    def test_the_owners_reply_to_a_coordinators_card_is_a_turn_of_its_thread_never_a_peer_message(self) -> None:
        resident = keep_the_coordinator("")
        assert resident is not None
        Task.objects.filter(pk=resident.pk).update(status=Task.Status.CLAIMED)
        card = open_card("341.1")
        card.parked_task = resident
        card.save(update_fields=["parked_task"])
        client = MagicMock(unreachable={})
        client.sessions.return_value = [{"task": resident.pk, "ticket": resident.ticket_id, "state": "idle"}]
        client.follow_up.return_value = {"outcome": "accepted_new_turn", "code": None, "accepted_at": "now"}
        backend = Backend(user_id=OWNER_SLACK_ID)
        backend.message_meta["341.2"] = {"ts": "341.2", "thread_ts": "341.1"}
        assert owner_event(backend, ts="341.2", root="341.1", text="Which merge request is this?") is not None

        with (
            tempfile.TemporaryDirectory(prefix="t3-card-", dir="/tmp") as directory,
            live_mailbox.LiveMailboxBroker(runtime_dir=Path(directory)) as broker,
        ):
            peer = broker.register(
                room=str(resident.ticket_id), harness="claude_sdk", label=f"coordinating task {resident.pk}"
            )
            with (
                patch.object(live_mailbox, "shared_broker", return_value=broker),
                patch("teatree.loop.slack_answer.coordinator_route.LiveClient", return_value=client),
            ):
                run_cycle(backend)
            pushed = asyncio.run(MailboxClient(peer.socket_path, peer.token).inbox())["messages"]

        assert pushed == []
        (task_pk, sent), _kwargs = client.follow_up.call_args
        assert task_pk == resident.pk
        assert "Which merge request is this?" in sent
        assert ThreadBinding.objects.filter(channel="D1", thread_ts="341.1").exists()

    def test_responsible_agent_receives_subject_and_thread_without_closing_card(self) -> None:
        message, card, reply, backend = self._reply_with_peer()

        assert "Show me the rule" in message
        assert "https://github.com/acme/widgets/issues/42" in message
        assert "335.1" in message
        assert card.is_pending
        assert reply.answer_kind == "delegated"
        assert not backend.replies
        assert not Task.objects.filter(phase="coordinating").exists()

    def test_a_reply_no_agent_is_responsible_for_goes_to_the_live_coordinator_never_the_attended_peer(self) -> None:
        card = open_card("335.1")

        sent, attended_inbox, reply, backend, resident = self._reply_nobody_is_responsible_for(card)

        assert "Show me the rule" in sent
        assert "Approve the change?" in sent
        assert attended_inbox == []
        assert reply.answer_kind == "delegated"
        assert not backend.replies
        assert list(Task.objects.filter(phase="coordinating").values_list("pk", flat=True)) == [resident.pk]
        assert DeferredQuestion.objects.get(pk=card.pk).is_pending

    def test_the_live_coordinators_answer_is_bound_to_the_card_thread_and_the_card_stays_open(self) -> None:
        card = open_card("337.1")

        self._reply_nobody_is_responsible_for(card)

        assert ThreadBinding.objects.filter(channel="D1", thread_ts="337.1").exists()
        assert DeferredQuestion.objects.get(pk=card.pk).is_pending

    def test_action_card_discussion_reaches_agent_without_accepting_action(self) -> None:
        message, card, reply, backend = self._reply_with_peer(action=True)

        assert "Show me the rule" in message
        assert card.is_pending
        assert reply.answer_kind == "delegated"
        assert not backend.replies

    def test_unreachable_responsible_agent_gets_a_durable_followup(self) -> None:
        card = open_card("340.1")
        ticket = planned_ticket(issue_url="https://github.com/acme/widgets/issues/43")
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")
        card.parked_task = task
        card.save(update_fields=["parked_task"])
        backend = Backend(user_id=OWNER_SLACK_ID)
        backend.message_meta["340.2"] = {"ts": "340.2", "thread_ts": "340.1"}
        reply = owner_event(backend, ts="340.2", root="340.1", text="Show me the rule")
        assert reply is not None

        run_cycle(backend)

        card.refresh_from_db()
        reply.refresh_from_db()
        child = task.child_tasks.get()
        assert "Show me the rule" in child.execution_reason
        assert "340.1" in child.execution_reason
        assert card.is_pending
        assert reply.answer_kind == "delegated"

    def test_peer_that_does_not_accept_gets_a_durable_followup(self) -> None:
        card = open_card("341.1")
        ticket = planned_ticket(issue_url="https://github.com/acme/widgets/issues/44")
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")
        card.parked_task = task
        card.save(update_fields=["parked_task"])
        backend = Backend(user_id=OWNER_SLACK_ID)
        backend.message_meta["341.2"] = {"ts": "341.2", "thread_ts": "341.1"}
        reply = owner_event(backend, ts="341.2", root="341.1", text="Show me the rule")
        assert reply is not None

        with patch("teatree.loop.slack_answer.card_discussion._send", return_value=(False, True)):
            run_cycle(backend)

        assert task.child_tasks.count() == 1
        assert "Show me the rule" in task.child_tasks.get().execution_reason
        assert DeferredQuestion.objects.get(pk=card.pk).is_pending

    def test_routing_error_releases_the_inbound_reply_for_retry(self) -> None:
        card = open_card("342.1")
        backend = Backend(user_id=OWNER_SLACK_ID)
        backend.message_meta["342.2"] = {"ts": "342.2", "thread_ts": "342.1"}
        reply = owner_event(backend, ts="342.2", root="342.1", text="Show me the rule")
        assert reply is not None

        with patch(
            "teatree.loop.slack_answer.card_discussion.route_card_discussion",
            side_effect=RuntimeError("db unavailable"),
        ):
            report = run_cycle(backend)

        reply.refresh_from_db()
        assert card.is_pending
        assert report.errors == 1
        assert reply.loop_replied_at is None

    def test_nobody_responsible_and_no_session_connected_starts_the_coordinator(self) -> None:
        card = open_card("346.1")
        backend = Backend(user_id=OWNER_SLACK_ID)
        backend.message_meta["346.2"] = {"ts": "346.2", "thread_ts": "346.1"}
        reply = owner_event(backend, ts="346.2", root="346.1", text="Show me the rule")
        assert reply is not None

        with (
            tempfile.TemporaryDirectory(prefix="t3-card-", dir="/tmp") as directory,
            live_mailbox.LiveMailboxBroker(runtime_dir=Path(directory)) as broker,
            patch.object(live_mailbox, "shared_broker", return_value=broker),
        ):
            reports = [run_cycle(backend) for _ in range(3)]

        reply.refresh_from_db()
        assert backend.replies == []
        assert [report.dispatched for report in reports] == [1, 0, 0]
        assert Task.objects.filter(phase="coordinating", slack_origin__slack_ts="346.1").count() == 1
        assert reply.answer_kind == "delegated"
        assert DeferredQuestion.objects.get(pk=card.pk).is_pending

    def test_the_first_reply_nobody_takes_starts_the_one_coordinator_naming_its_card_and_the_others_wait(
        self,
    ) -> None:
        backend = Backend(user_id=OWNER_SLACK_ID)
        cards = []
        for index in range(3):
            root, timestamp = f"{900 + index}.1", f"{900 + index}.2"
            cards.append(open_card(root))
            backend.message_meta[timestamp] = {"ts": timestamp, "thread_ts": root}
            assert owner_event(backend, ts=timestamp, root=root, text="Show me the rule") is not None

        with (
            tempfile.TemporaryDirectory(prefix="t3-card-", dir="/tmp") as directory,
            live_mailbox.LiveMailboxBroker(runtime_dir=Path(directory)) as broker,
            patch.object(live_mailbox, "shared_broker", return_value=broker),
        ):
            reports = [run_cycle(backend) for _ in range(2)]

        assert [report.dispatched for report in reports] == [1, 0]
        assert [report.held for report in reports] == [2, 2]
        [task] = Task.objects.filter(phase="coordinating")
        assert f"open card {cards[0].pk}," in task.execution_reason
        assert "The widget rollout plan" in task.execution_reason
        assert "Show me the rule" in task.execution_reason
        assert all(DeferredQuestion.objects.get(pk=card.pk).is_pending for card in cards)
        assert backend.replies == []
        assert {emoji for _channel, _ts, emoji in backend.reactions} == {"eyes"}

    def test_a_reply_nobody_takes_reaches_the_idle_coordinator_as_its_next_turn_and_starts_no_task(self) -> None:
        resident = keep_the_coordinator("")
        assert resident is not None
        Task.objects.filter(pk=resident.pk).update(status=Task.Status.CLAIMED)
        backend = Backend(user_id=OWNER_SLACK_ID)
        card = open_card("910.1")
        backend.message_meta["910.2"] = {"ts": "910.2", "thread_ts": "910.1"}
        assert owner_event(backend, ts="910.2", root="910.1", text="Show me the rule") is not None
        client = MagicMock(unreachable={})
        client.sessions.return_value = [{"task": resident.pk, "ticket": resident.ticket_id, "state": "idle"}]
        client.follow_up.return_value = {"outcome": "accepted_new_turn", "code": None, "accepted_at": "now"}

        with (
            tempfile.TemporaryDirectory(prefix="t3-card-", dir="/tmp") as directory,
            live_mailbox.LiveMailboxBroker(runtime_dir=Path(directory)) as broker,
            patch.object(live_mailbox, "shared_broker", return_value=broker),
            patch("teatree.loop.slack_answer.coordinator_route.LiveClient", return_value=client),
        ):
            report = run_cycle(backend)

        (task_pk, sent), _kwargs = client.follow_up.call_args
        assert task_pk == resident.pk
        assert f"open card {card.pk}," in sent
        assert "Show me the rule" in sent
        assert report.dispatched == 1
        assert list(Task.objects.filter(phase="coordinating").values_list("pk", flat=True)) == [resident.pk]
        assert DeferredQuestion.objects.get(pk=card.pk).is_pending

    def _card_with_an_absent_agent(self, root: str) -> DeferredQuestion:
        card = open_card(root)
        ticket = planned_ticket(issue_url=f"https://github.com/acme/widgets/issues/{root.replace('.', '')}")
        card.task_session = Session.objects.create(ticket=ticket)
        card.save(update_fields=["task_session"])
        return card

    def test_unrouted_card_replies_do_not_starve_new_card_and_direct_message(self) -> None:
        backend = Backend(user_id=OWNER_SLACK_ID)
        for index in range(10):
            root = f"360.{index * 2 + 1:04d}"
            ts = f"360.{index * 2 + 2:04d}"
            self._card_with_an_absent_agent(root)
            backend.message_meta[ts] = {"ts": ts, "thread_ts": root}
            assert owner_event(backend, ts=ts, root=root, text="Show me the rule") is not None

        with (
            tempfile.TemporaryDirectory(prefix="t3-card-", dir="/tmp") as directory,
            live_mailbox.LiveMailboxBroker(runtime_dir=Path(directory)) as broker,
            patch.object(live_mailbox, "shared_broker", return_value=broker),
        ):
            run_cycle(backend)
            assert DeferredQuestion.objects.filter(audits__action="reply_unrouted").count() == 10
            newer = open_card("361.1")
            option_reply = owner_event(backend, ts="361.2", root="361.1", text="approve")
            direct_message = owner_event(backend, ts="361.3", root="", text="Please inspect the build")
            assert option_reply is not None
            assert direct_message is not None
            reports = [run_cycle(backend) for _ in range(4)]

        newer.refresh_from_db()
        direct_message.refresh_from_db()
        assert newer.answer_text == "Approve"
        assert direct_message.answer_kind == PendingChatInjection.AnswerKind.DELEGATED
        assert sum(report.answered_question for report in reports) == 1
        assert sum(report.dispatched for report in reports) == 1
        assert backend.replies == []

    def test_nothing_is_posted_when_the_thread_cannot_be_read_back(self) -> None:
        self._card_with_an_absent_agent("348.1")
        backend = Backend(user_id=OWNER_SLACK_ID)
        backend.message_meta["348.2"] = {"ts": "348.2", "thread_ts": "348.1"}
        assert owner_event(backend, ts="348.2", root="348.1", text="Show me the rule") is not None
        backend.read_after_post = False

        with (
            tempfile.TemporaryDirectory(prefix="t3-card-", dir="/tmp") as directory,
            live_mailbox.LiveMailboxBroker(runtime_dir=Path(directory)) as broker,
            patch.object(live_mailbox, "shared_broker", return_value=broker),
        ):
            for _ in range(3):
                run_cycle(backend)

        assert backend.replies == []

    def test_responsible_task_that_cannot_resume_gets_no_status_post(self) -> None:
        self._assert_unresumable_task_gets_no_status_post(Ticket.objects.create(), root="347.1", reply="347.2")

    def test_responsible_conversation_build_task_that_cannot_resume_gets_no_status_post(self) -> None:
        conversation = Ticket.objects.create(issue_url=slack_conversation_anchor(channel="D1", slack_ts="1.0"))
        self._assert_unresumable_task_gets_no_status_post(conversation, root="348.1", reply="348.2")

    def _assert_unresumable_task_gets_no_status_post(self, ticket: Ticket, *, root: str, reply: str) -> None:
        card = open_card(root)
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")
        card.parked_task = task
        card.save(update_fields=["parked_task"])
        backend = Backend(user_id=OWNER_SLACK_ID)
        backend.message_meta[reply] = {"ts": reply, "thread_ts": root}
        assert owner_event(backend, ts=reply, root=root, text="Show me the rule") is not None

        with (
            tempfile.TemporaryDirectory(prefix="t3-card-", dir="/tmp") as directory,
            live_mailbox.LiveMailboxBroker(runtime_dir=Path(directory)) as broker,
            patch.object(live_mailbox, "shared_broker", return_value=broker),
        ):
            run_cycle(backend)
            run_cycle(backend)

        assert backend.replies == []
        assert not task.child_tasks.exists()
        assert DeferredQuestion.objects.get(pk=card.pk).is_pending

    def test_a_second_cycle_does_not_hand_the_reply_to_the_live_coordinator_twice(self) -> None:
        card = open_card("343.1")

        _sent, attended_inbox, _reply, _backend, _resident = self._reply_nobody_is_responsible_for(card, cycles=2)

        assert attended_inbox == []
        assert DeferredQuestion.objects.get(pk=card.pk).is_pending

    def test_card_without_options_still_routes_discussion_to_the_live_coordinator(self) -> None:
        card = DeferredQuestion.record(
            "Which dependency should we use?",
            card=replace(OWNER_CARD, options=()),
            slack_channel="D1",
            slack_ts="345.1",
        )

        sent, attended_inbox, _reply, _backend, _resident = self._reply_nobody_is_responsible_for(card)

        assert "Show me the rule" in sent
        assert attended_inbox == []
        assert DeferredQuestion.objects.get(pk=card.pk).is_pending


class TestAnOwnerReplyWhileAnEscalationIsOpen(TestCase):
    def test_the_resumed_coordinator_is_told_its_answer_is_posted_in_the_thread(self) -> None:
        ticket = planned_ticket(issue_url="https://github.com/acme/widgets/issues/44")
        session = Session.objects.create(ticket=ticket)
        asker = Task.objects.create(ticket=ticket, session=session, phase="planning", status=Task.Status.CLAIMED)
        Task.objects.create(ticket=ticket, session=session, phase="answering", status=Task.Status.COMPLETED)
        record_request(asker, kind=INTERNAL_KIND, message="Which of the two orders should I follow")
        ThreadBinding.objects.create(channel="D1", thread_ts="336.1", ticket=ticket)
        backend = Backend(user_id=OWNER_SLACK_ID)
        backend.message_meta["336.2"] = {"ts": "336.2", "thread_ts": "336.1"}
        assert owner_event(backend, ts="336.2", root="336.1", text="Take the second one") is not None

        with (
            tempfile.TemporaryDirectory(prefix="t3-card-", dir="/tmp") as directory,
            live_mailbox.LiveMailboxBroker(runtime_dir=Path(directory)) as broker,
            patch.object(live_mailbox, "shared_broker", return_value=broker),
        ):
            run_cycle(backend)

        [resumed] = Task.objects.filter(ticket=ticket, phase="answering", status=Task.Status.PENDING)
        assert "Take the second one" in resumed.execution_reason
        assert "your answer is posted in this thread" in resumed.execution_reason
        assert "notify reply" not in resumed.execution_reason

    def test_with_a_live_resident_the_reply_is_its_turn_in_the_escalation_thread(self) -> None:
        ticket = planned_ticket(issue_url="https://github.com/acme/widgets/issues/45")
        session = Session.objects.create(ticket=ticket)
        asker = Task.objects.create(ticket=ticket, session=session, phase="planning", status=Task.Status.CLAIMED)
        record_request(asker, kind=INTERNAL_KIND, message="Which of the two orders should I follow")
        ThreadBinding.objects.create(channel="D1", thread_ts="338.1", ticket=ticket)
        resident = keep_the_coordinator("")
        assert resident is not None
        Task.objects.filter(pk=resident.pk).update(status=Task.Status.CLAIMED)
        client = MagicMock(unreachable={})
        client.sessions.return_value = [{"task": resident.pk, "ticket": resident.ticket_id, "state": "idle"}]
        client.follow_up.return_value = {"outcome": "accepted_new_turn", "code": None, "accepted_at": "now"}
        backend = Backend(user_id=OWNER_SLACK_ID)
        backend.message_meta["338.2"] = {"ts": "338.2", "thread_ts": "338.1"}
        assert owner_event(backend, ts="338.2", root="338.1", text="Take the second one") is not None

        with (
            tempfile.TemporaryDirectory(prefix="t3-card-", dir="/tmp") as directory,
            live_mailbox.LiveMailboxBroker(runtime_dir=Path(directory)) as broker,
            patch.object(live_mailbox, "shared_broker", return_value=broker),
            patch("teatree.loop.slack_answer.coordinator_route.LiveClient", return_value=client),
        ):
            run_cycle(backend)

        (task_pk, sent), _kwargs = client.follow_up.call_args
        assert task_pk == resident.pk
        assert "Take the second one" in sent
        assert SessionCommand.objects.filter(task=resident, answer_channel="D1", answer_thread_ts="338.1").exists()
        assert not Task.objects.filter(ticket=ticket, phase="answering", status=Task.Status.PENDING).exists()
