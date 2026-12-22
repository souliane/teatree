"""An admin's free text on a card reaches the coordinator in its thread; an order outside the options settles it."""

from dataclasses import replace
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase
from django.utils import timezone

from teatree.core.intake.start_card_options import TICKET_KEY
from teatree.core.modelkit.answer_text import ORDER_KEY
from teatree.core.modelkit.question_card import CardOption
from teatree.core.models import DeferredQuestion, DmContext, PendingChatInjection, Session, Task, ThreadBinding, Ticket
from teatree.loop.inbound_reading import InboundIntent, InboundReading, ReadingSource
from teatree.loop.question_binding import CardThreadStop, UnmatchedCardThread
from teatree.loop.slack_answer.card_discussion import hand_card_order, route_card_result
from teatree.loop.slack_answer.coalescing import _coalesce
from teatree.loop.slack_answer.coordinator_keeper import keep_the_coordinator
from teatree.loop.slack_answer.cycle import SlackAnswerReport, run_slack_answer_cycle
from teatree.loop.slack_answer.orchestration import WorkOrigin
from teatree.types import START_TICKET_CARD
from tests._owner_channel import ARCHITECTURE_CARD, OWNER_SLACK_ID, tap_on_slack
from tests._thread_card_kit import CHANNEL, Backend, assert_one_coordinator_task, open_card, owner_event, run_cycle
from tests.factories import planned_ticket


def _owner_writes_free_text(backend: Backend, root: str, ts: str, text: str = "Something else") -> None:
    backend.message_meta[ts] = {"ts": ts, "thread_ts": root}
    assert owner_event(backend, ts=ts, root=root, text=text) is not None


class TestOwnerFreeTextOnACard(TestCase):
    def test_the_coordinator_is_told_its_answer_is_posted_and_that_it_cannot_decide_the_card(self) -> None:
        card = open_card("338.1")
        backend = Backend(user_id=OWNER_SLACK_ID)
        _owner_writes_free_text(backend, "338.1", "338.2")

        run_cycle(backend)

        question = assert_one_coordinator_task(card, ["338.2"]).slack_origin["question"]
        assert "your answer is posted in this thread" in question
        assert "cannot decide the card" in question
        assert "act on it" not in question
        assert "notify reply" not in question

    def test_a_typed_option_in_the_same_thread_still_answers_the_card(self) -> None:
        card = open_card("338.1")
        backend = Backend(user_id=OWNER_SLACK_ID)
        _owner_writes_free_text(backend, "338.1", "338.2")
        run_cycle(backend)
        assert owner_event(backend, ts="338.3", root="338.1", text="Approve") is not None

        report = run_cycle(backend)

        card.refresh_from_db()
        assert (card.answer_text, report.answered_question) == ("Approve", 1)
        assert Task.objects.filter(phase="coordinating").count() == 1

    def test_a_button_tap_in_the_same_thread_still_answers_the_card(self) -> None:
        card = open_card("338.1")
        backend = Backend(user_id=OWNER_SLACK_ID)
        _owner_writes_free_text(backend, "338.1", "338.2")
        run_cycle(backend)

        assert tap_on_slack(card, "Decline")

        card.refresh_from_db()
        assert card.answer_text == "Decline"


class TestAnotherSendersFreeTextOnACard(TestCase):
    def test_nothing_is_posted_the_reply_is_kept_and_no_coordinator_starts(self) -> None:
        card = open_card("339.1")
        backend = Backend(user_id=OWNER_SLACK_ID)
        reply = PendingChatInjection.record(
            channel="D1",
            slack_ts="339.2",
            text="Something else",
            context=DmContext(user_id="U_OTHER", thread_ts="339.1"),
        )
        assert reply is not None
        [unit] = _coalesce([reply])

        handled = route_card_result(
            backend, unit, UnmatchedCardThread(CardThreadStop.OPTIONS_ONLY, card.pk), SlackAnswerReport()
        )

        reply.refresh_from_db()
        assert handled
        assert backend.replies == []
        assert reply.answer_kind == PendingChatInjection.AnswerKind.UNANSWERED
        assert not Task.objects.filter(phase="coordinating").exists()


class TestACoordinatorAlreadyRunning(TestCase):
    def test_a_second_free_text_starts_no_second_coordinator_and_is_kept_for_the_next_cycle(self) -> None:
        open_card("340.1")
        backend = Backend(user_id=OWNER_SLACK_ID)
        _owner_writes_free_text(backend, "340.1", "340.2")
        run_cycle(backend)
        _owner_writes_free_text(backend, "340.1", "340.3", "And another thing")

        report = run_cycle(backend)

        held = PendingChatInjection.objects.get(slack_ts="340.3")
        assert Task.objects.filter(phase="coordinating").count() == 1
        assert (report.held, report.dispatched, backend.replies) == (1, 0, [])
        assert held.answer_kind == PendingChatInjection.AnswerKind.UNANSWERED

    def test_the_kept_free_text_starts_its_coordinator_once_the_running_one_has_finished(self) -> None:
        open_card("340.1")
        backend = Backend(user_id=OWNER_SLACK_ID)
        _owner_writes_free_text(backend, "340.1", "340.2")
        run_cycle(backend)
        _owner_writes_free_text(backend, "340.1", "340.3", "And another thing")
        run_cycle(backend)
        Task.objects.filter(phase="coordinating").update(status=Task.Status.COMPLETED)

        report = run_cycle(backend)

        assert Task.objects.filter(phase="coordinating").count() == 2
        assert (report.held, report.dispatched, backend.replies) == (0, 1, [])

    def test_a_retry_of_the_message_that_started_the_running_coordinator_is_not_held(self) -> None:
        card = open_card("340.1")
        backend = Backend(user_id=OWNER_SLACK_ID)
        _owner_writes_free_text(backend, "340.1", "340.2")
        run_cycle(backend)
        assert PendingChatInjection.objects.get(slack_ts="340.2").unmark_loop_replied()

        report = run_cycle(backend)

        assert_one_coordinator_task(card, ["340.2"])
        assert (report.held, report.dispatched) == (0, 1)


class TestACoordinatorNoWorkerPickedUp(TestCase):
    def test_a_reply_held_behind_a_never_claimed_coordinator_retires_it_and_starts_its_own(self) -> None:
        open_card("341.1")
        backend = Backend(user_id=OWNER_SLACK_ID)
        _owner_writes_free_text(backend, "341.1", "341.2")
        run_cycle(backend)
        [stuck] = Task.objects.filter(phase="coordinating")
        Task.objects.filter(pk=stuck.pk).update(created_at=timezone.now() - timedelta(hours=2))
        _owner_writes_free_text(backend, "341.1", "341.3", "Are you there?")

        report = run_cycle(backend)

        stuck.refresh_from_db()
        assert (stuck.status, "superseded" in stuck.failure_reason) == (Task.Status.FAILED, True)
        [fresh] = Task.objects.filter(phase="coordinating", status__in=Task.Status.active())
        assert "341.3" in fresh.slack_origin["coalesced_ts"]
        assert (report.held, report.dispatched) == (0, 1)

    def test_a_reply_on_another_card_waits_until_its_neighbours_unstarted_coordinator_finishes(
        self,
    ) -> None:
        open_card("343.1")
        open_card("344.1")
        backend = Backend(user_id=OWNER_SLACK_ID)
        _owner_writes_free_text(backend, "343.1", "343.2")
        run_cycle(backend)
        [neighbour] = Task.objects.filter(phase="coordinating")
        Task.objects.filter(pk=neighbour.pk).update(created_at=timezone.now() - timedelta(hours=2))
        _owner_writes_free_text(backend, "344.1", "344.2", "And this one?")

        report = run_cycle(backend)

        neighbour.refresh_from_db()
        assert (neighbour.status, "superseded" in neighbour.failure_reason) == (Task.Status.PENDING, False)
        assert Task.objects.filter(phase="coordinating").count() == 1
        assert (report.held, report.dispatched) == (1, 0)
        Task.objects.filter(pk=neighbour.pk).update(status=Task.Status.COMPLETED)

        assert run_cycle(backend).dispatched == 1
        assert Task.objects.filter(phase="coordinating").count() == 2

    def test_a_reply_behind_a_coordinator_a_worker_claimed_still_waits(self) -> None:
        open_card("342.1")
        backend = Backend(user_id=OWNER_SLACK_ID)
        _owner_writes_free_text(backend, "342.1", "342.2")
        run_cycle(backend)
        Task.objects.filter(phase="coordinating").update(
            created_at=timezone.now() - timedelta(hours=2), claimed_at=timezone.now()
        )
        _owner_writes_free_text(backend, "342.1", "342.3", "Are you there?")

        report = run_cycle(backend)

        assert Task.objects.filter(phase="coordinating", status__in=Task.Status.active()).count() == 1
        assert (report.held, report.dispatched) == (1, 0)


@pytest.mark.parametrize("card_ts", ["350.1", "350.2"], ids=["the-card-opens-the-thread", "a-card-nested-in-it"])
@pytest.mark.django_db
class TestACardInAWorkTicketsDmThread:
    """The owner's free text there starts the coordinator on their standing conversation, never on the work ticket."""

    def test_the_coordinator_runs_on_the_standing_conversation_never_on_the_work_ticket(self, card_ts: str) -> None:
        work = Ticket.objects.create(overlay="", issue_url="https://forge.example/team/repo/-/issues/77")
        ThreadBinding.bind(ticket=work, channel=CHANNEL, thread_ts="350.1")
        card = open_card(card_ts)
        backend = Backend(user_id=OWNER_SLACK_ID)
        backend.thread_replies["350.1"] = [{"ts": "350.1"}, {"ts": "350.2", "thread_ts": "350.1"}]
        _owner_writes_free_text(backend, "350.1", "350.3", "Why is this stuck?")

        run_cycle(backend)
        _owner_writes_free_text(backend, "350.1", "350.3", "Why is this stuck?")
        run_cycle(backend)

        coordinator = Task.objects.get(phase="coordinating")
        card.refresh_from_db()
        assert coordinator.ticket.is_standing_conversation()
        assert coordinator.ticket != work
        assert not Task.objects.filter(ticket=work).exists()
        assert list(
            ThreadBinding.objects.filter(channel=CHANNEL, thread_ts="350.1").values_list("ticket", flat=True)
        ) == [work.pk]
        assert card.is_pending
        assert backend.replies == []


def _model_reading(text: str) -> InboundReading:
    return InboundReading(
        intent=InboundIntent.QUESTION if "?" in text else InboundIntent.INSTRUCTION,
        answerable=False,
        work_summary=text,
        source=ReadingSource.MODEL,
    )


def _model_cycle(backend: Backend) -> SlackAnswerReport:
    return run_slack_answer_cycle(messaging_resolver=lambda _overlay: backend, reader=_model_reading)


_ORDER = "Print the urgent labels and keep the limit"
_CAP_CARD_ORDER = "don\u2019t change the shelves, print fewer labels ... 50 a day is the limit"
_CAP_CARD_QUESTION = "The label printer passed its daily limit: print the rest tomorrow, or raise the limit?"
_CAP_CARD = replace(
    ARCHITECTURE_CARD,
    options=(
        CardOption("Print the rest tomorrow", "The rest waits in the queue.", recommended=True),
        CardOption("Raise the limit", "I raise the limit to 80 labels."),
    ),
)


class TestAnOrderOutsideTheOptions(TestCase):
    def test_an_order_on_a_start_card_names_the_hold_among_the_coordinators_moves(self) -> None:
        ticket = Ticket.objects.create(issue_url="https://gitlab.com/team/repo/-/issues/96", role=Ticket.Role.AUTHOR)
        card = open_card("370.1")
        DeferredQuestion.objects.filter(pk=card.pk).update(
            dedupe_marker=f"{START_TICKET_CARD}{ticket.pk}:0", evidence={**card.evidence, TICKET_KEY: ticket.pk}
        )
        backend = Backend(user_id=OWNER_SLACK_ID)
        _owner_writes_free_text(backend, "370.1", "370.2", _ORDER)

        _model_cycle(backend)

        [task] = Task.objects.filter(phase="coordinating")
        assert f"ticket_transition {ticket.pk} put_on_hold" in task.slack_origin["question"]

    def test_it_settles_the_card_with_the_admins_words_and_starts_one_coordinator_task_in_the_card_thread(self) -> None:
        card = open_card("360.1")
        backend = Backend(user_id=OWNER_SLACK_ID)
        _owner_writes_free_text(backend, "360.1", "360.2", _ORDER)

        _model_cycle(backend)
        _model_cycle(backend)

        card.refresh_from_db()
        [task] = Task.objects.filter(phase="coordinating")
        assert (card.is_pending, card.answer_text, card.applied_at is not None) == (False, _ORDER, True)
        assert _ORDER in task.slack_origin["question"]
        assert f"slack:{OWNER_SLACK_ID}" in task.slack_origin["question"]
        assert (task.slack_origin["channel"], task.slack_origin["slack_ts"]) == (CHANNEL, "360.1")

    def test_with_an_idle_live_coordinator_the_order_is_its_next_turn_and_no_task_starts(self) -> None:
        self._assert_the_live_coordinator_takes_the_order("idle", "365")

    def test_with_a_busy_live_coordinator_the_order_is_queued_as_its_next_turn_and_no_task_starts(self) -> None:
        self._assert_the_live_coordinator_takes_the_order("busy", "366")

    def test_a_second_hand_over_of_the_same_card_during_the_first_starts_no_task(self) -> None:
        resident = keep_the_coordinator("")
        assert resident is not None
        Task.objects.filter(pk=resident.pk).update(status=Task.Status.CLAIMED)
        card = open_card("367.1")
        second: list[int | None] = []

        def second_hand_over_meanwhile(*_args: object, **_kwargs: object) -> dict[str, object]:
            origin = WorkOrigin(
                overlay="",
                channel=CHANNEL,
                slack_ts="367.1",
                coalesced_ts=(),
                text="the same reply",
                thread_root="367.1",
            )
            second.append(hand_card_order(DeferredQuestion.objects.get(pk=card.pk), origin))
            return {"outcome": "accepted_new_turn", "code": None, "accepted_at": "now"}

        client = MagicMock(unreachable={})
        client.sessions.return_value = [{"task": resident.pk, "ticket": resident.ticket_id, "state": "idle"}]
        client.follow_up.side_effect = second_hand_over_meanwhile
        backend = Backend(user_id=OWNER_SLACK_ID)
        _owner_writes_free_text(backend, "367.1", "367.2", _ORDER)

        with patch("teatree.loop.slack_answer.coordinator_route.LiveClient", return_value=client):
            _model_cycle(backend)

        card.refresh_from_db()
        assert second == [None]
        assert card.evidence[ORDER_KEY] == resident.pk
        assert list(Task.objects.filter(phase="coordinating").values_list("pk", flat=True)) == [resident.pk]

    def _assert_the_live_coordinator_takes_the_order(self, state: str, root: str) -> None:
        resident = keep_the_coordinator("")
        assert resident is not None
        Task.objects.filter(pk=resident.pk).update(status=Task.Status.CLAIMED)
        client = MagicMock(unreachable={})
        client.sessions.return_value = [{"task": resident.pk, "ticket": resident.ticket_id, "state": state}]
        client.follow_up.return_value = {
            "outcome": "accepted_new_turn" if state == "idle" else "accepted_next_turn",
            "code": None,
            "accepted_at": "now",
        }
        card = open_card(f"{root}.1")
        backend = Backend(user_id=OWNER_SLACK_ID)
        _owner_writes_free_text(backend, f"{root}.1", f"{root}.2", _ORDER)

        with patch("teatree.loop.slack_answer.coordinator_route.LiveClient", return_value=client):
            _model_cycle(backend)
            _model_cycle(backend)

        card.refresh_from_db()
        (task_pk, sent), _kwargs = client.follow_up.call_args
        assert client.follow_up.call_count == 1
        assert task_pk == resident.pk
        assert _ORDER in sent
        assert (card.is_pending, card.applied_at is not None, card.evidence[ORDER_KEY]) == (False, True, resident.pk)
        assert list(Task.objects.filter(phase="coordinating").values_list("pk", flat=True)) == [resident.pk]

    def test_on_a_card_a_task_waits_on_the_order_resumes_that_task_and_lands_on_its_work_item(self) -> None:
        card = open_card("363.1")
        ticket = planned_ticket()
        parked = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")
        card.parked_task = parked
        card.save(update_fields=["parked_task"])
        backend = Backend(user_id=OWNER_SLACK_ID)
        _owner_writes_free_text(backend, "363.1", "363.2", _CAP_CARD_ORDER)

        _model_cycle(backend)

        card.refresh_from_db()
        ticket.refresh_from_db()
        [resumed] = parked.child_tasks.all()
        assert (card.is_pending, card.answer_text) == (False, _CAP_CARD_ORDER)
        assert _CAP_CARD_ORDER in resumed.execution_reason
        assert _CAP_CARD_ORDER in ticket.context
        assert not Task.objects.filter(phase="coordinating").exists()

    def test_the_card_2122_order_settles_the_card_and_it_no_longer_lists_the_rejected_options(self) -> None:
        card = DeferredQuestion.record(_CAP_CARD_QUESTION, slack_channel=CHANNEL, slack_ts="364.1", card=_CAP_CARD)
        backend = Backend(user_id=OWNER_SLACK_ID)
        _owner_writes_free_text(backend, "364.1", "364.2", _CAP_CARD_ORDER)

        _model_cycle(backend)

        card.refresh_from_db()
        [task] = Task.objects.filter(phase="coordinating")
        [closed] = [update for update in backend.updates if update.get("ts") == "364.1"]
        assert (card.is_pending, card.answer_text) == (False, _CAP_CARD_ORDER)
        assert _CAP_CARD_ORDER in task.slack_origin["question"]
        assert not any(option.label in str(closed.get("blocks")) for option in _CAP_CARD.options)

    def test_a_heuristic_reading_never_settles_the_card(self) -> None:
        card = open_card("361.1")
        backend = Backend(user_id=OWNER_SLACK_ID)
        _owner_writes_free_text(backend, "361.1", "361.2", _ORDER)

        run_cycle(backend)

        card.refresh_from_db()
        assert card.is_pending


class TestAQuestionInTheCardThread(TestCase):
    def test_it_keeps_the_card_pending_and_the_answer_goes_to_that_thread(self) -> None:
        card = open_card("362.1")
        backend = Backend(user_id=OWNER_SLACK_ID)
        _owner_writes_free_text(backend, "362.1", "362.2", "What is this card about?")

        _model_cycle(backend)

        card.refresh_from_db()
        [task] = Task.objects.filter(phase="coordinating")
        assert card.is_pending
        assert (task.slack_origin["channel"], task.slack_origin["slack_ts"]) == (CHANNEL, "362.1")
        assert backend.replies == []
