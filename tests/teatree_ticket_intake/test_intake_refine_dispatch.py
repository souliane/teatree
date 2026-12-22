import json
from collections.abc import Iterator
from contextlib import ExitStack
from unittest.mock import MagicMock, Mock, patch

import pytest
from django.contrib.auth import get_user_model
from django.db import DatabaseError

from teatree.agents import one_shot
from teatree.agents.coordinator_session import deliver_turn_answer, start_queued_turn
from teatree.agents.live_client import LiveDeliveryUnknownError
from teatree.core.factory.yield_gate import yield_collapse_denial
from teatree.core.intake.start_card_options import Verb
from teatree.core.modelkit.answer_text import ORDER_KEY
from teatree.core.models import OperatorIdentity, SessionCommand, Task, ThreadBinding
from teatree.core.models.asker import asker_is_admin
from teatree.core.models.deferred_question import DeferredQuestion, DeferredQuestionAudit
from teatree.loop.owner_identity import AskerLevel
from teatree.loop.slack_answer.coordinator_conversation import recent_dm_conversation
from teatree.loop.slack_answer.orchestration import COORDINATING_PHASE
from teatree.owner_asks import option_reading
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.ticket_intake import intake_start_gate as gate
from tests._label_events_kit import COLLEAGUE, OWNER, registry
from tests._start_card_kit import with_recorded_refine
from tests.teatree_core.intake.test_start_card_answered_in_words import _Model
from tests.teatree_owner_asks.test_owner_expedite import RecordingBackend, _cycle, _owner_message
from tests.teatree_ticket_intake.test_intake_start_gate import _answer, _card_for, _cards, _url

pytestmark = pytest.mark.django_db

_DM = "D0OWNER"
_CARD_TS = "1800000000.000100"


@pytest.fixture(autouse=True)
def _operators_and_room_to_claim() -> Iterator[None]:
    registry(OWNER, COLLEAGUE)
    with (
        patch("teatree.core.intake.concurrency.INTAKE_TICKET_BUDGET", 3),
        patch("teatree.ticket_intake.intake_refine_dispatch.messaging_from_overlay", return_value=RecordingBackend()),
    ):
        yield


def _mirrored_card(iid: int = 1, *, card_ts: str = _CARD_TS) -> DeferredQuestion:
    card = with_recorded_refine(_card_for(iid))
    assert card.mark_mirrored(channel=_DM, slack_ts=card_ts)
    return card


def _refined_by_the_owner(iid: int = 1, *, card_ts: str = _CARD_TS) -> DeferredQuestion:
    card = _mirrored_card(iid, card_ts=card_ts)
    _answer(card, "refine")
    DeferredQuestionAudit.objects.create(question=card, action="answered", resolver_id="slack:U0OWNER")
    return card


def _model_reads(model: _Model) -> ExitStack:
    stack = ExitStack()
    stack.enter_context(patch.object(one_shot, "run_one_shot_strict", side_effect=model))
    stack.enter_context(
        patch.object(option_reading, "turn_cooldown", option_reading.TurnCooldown(option_reading.TURN_COOLDOWN_SECONDS))
    )
    return stack


def _coordinators() -> list[Task]:
    return list(Task.objects.filter(phase=COORDINATING_PHASE).select_related("ticket"))


class TestARefineAnswerOpensACoordinatorConversation:
    def test_refine_dispatches_one_coordinator_bound_to_the_card_thread_and_raises_no_new_card(self) -> None:
        card = _mirrored_card()
        _answer(card, "refine")

        assert gate.apply_answers() == 1

        [task] = _coordinators()
        binding = ThreadBinding.objects.get(ticket=task.ticket)
        assert (binding.channel, binding.thread_ts) == (_DM, _CARD_TS)
        assert _cards() == [card]
        card.refresh_from_db()
        assert card.applied_at is not None
        assert card.evidence[gate.REFINE_PENDING_KEY]["task"] == task.pk

    def test_a_hand_over_that_fails_leaves_the_answer_unapplied_for_the_next_sweep(self) -> None:
        card = _mirrored_card()
        _answer(card, "refine")

        with patch.object(gate, "_refine", side_effect=DatabaseError("the hand-over was lost")):
            assert gate.apply_answers() == 0
        card.refresh_from_db()
        assert (card.applied_at, _coordinators()) == (None, [])

        assert gate.apply_answers() == 1

        [task] = _coordinators()
        card.refresh_from_db()
        assert card.evidence[gate.REFINE_PENDING_KEY]["task"] == task.pk

    def test_the_coordinator_is_told_what_to_assess_and_to_ask_before_editing(self) -> None:
        card = _mirrored_card()
        _answer(card, "refine")
        gate.apply_answers()

        [task] = _coordinators()
        reason = task.execution_reason
        assert _url(1) in reason
        assert "Export button does nothing 1" in reason
        assert "The export button on the report page does nothing in Safari" in reason
        for word in ("stale", "superseded", "duplicate", "ready"):
            assert word in reason
        assert "apply this description?" in reason
        assert "never an amendment" in reason
        assert f"question #{card.pk}" in reason

    def test_the_admins_task_is_on_the_factory_row_and_a_collapsed_yield_never_holds_it(self) -> None:
        card = _mirrored_card()
        _answer(card, "refine")
        DeferredQuestionAudit.objects.create(question=card, action="answered", resolver_id="slack:U0OWNER")
        gate.apply_answers()

        [task] = _coordinators()
        assert task.ticket.requested_by == ""
        with patch("teatree.core.factory.yield_gate.read_yield_signal", return_value=MagicMock(collapsed=True)):
            assert yield_collapse_denial(task) is None

    @pytest.mark.parametrize(
        ("answerer", "level"), [("slack:U0OWNER", AskerLevel.ADMIN), ("slack:U0COLLEAGUE", AskerLevel.COLLEAGUE)]
    )
    def test_the_run_takes_the_level_of_the_person_who_answered(self, answerer: str, level: AskerLevel) -> None:
        colleague = get_user_model().objects.create_user(username="colleague")
        OperatorIdentity.objects.create(user=colleague, platform="slack", handle="U0COLLEAGUE")
        card = _mirrored_card()
        _answer(card, "refine")
        DeferredQuestionAudit.objects.create(question=card, action="answered", resolver_id=answerer)
        gate.apply_answers()

        [task] = _coordinators()
        assert task.slack_answer_context().get("asker_level") == level

    def test_an_answer_no_slack_audit_names_starts_no_admin_run(self) -> None:
        _answer(_mirrored_card(), "refine")
        gate.apply_answers()

        [task] = _coordinators()
        assert not asker_is_admin(task.slack_answer_context())

    def test_his_next_top_level_dm_is_not_taken_into_the_refine_thread(self) -> None:
        _answer(_mirrored_card(), "refine")
        gate.apply_answers()

        assert len(_coordinators()) == 1
        assert recent_dm_conversation(FACTORY_OVERLAY, _DM) is None

    def test_free_text_no_option_reads_goes_to_the_coordinator_once_and_raises_no_new_card(self) -> None:
        card = _mirrored_card()
        _answer(card, "rewrite the title first, it is misleading")
        model = _Model()

        with _model_reads(model):
            assert gate.apply_answers() == 1
            assert gate.apply_answers() == 0

        [task] = _coordinators()
        assert "rewrite the title first, it is misleading" in task.execution_reason
        assert len(model.prompts) == 1
        assert _cards() == [card]
        card.refresh_from_db()
        assert card.evidence[ORDER_KEY] == task.pk

    def test_free_text_the_model_reads_as_refine_opens_the_refine_conversation(self) -> None:
        card = _mirrored_card()
        _answer(card, "let the coordinator clean the description up first")

        with _model_reads(_Model(Verb.REFINE)):
            assert gate.apply_answers() == 1

        [task] = _coordinators()
        card.refresh_from_db()
        assert card.evidence[gate.REFINE_PENDING_KEY]["task"] == task.pk


class TestWhileTheRefineIsPending:
    def test_a_second_run_dispatches_nothing_more(self) -> None:
        card = _mirrored_card()
        _answer(card, "refine")
        gate.apply_answers()

        assert gate.apply_answers() == 0
        DeferredQuestion.objects.filter(pk=card.pk).update(applied_at=None)
        assert gate.apply_answers() == 1

        assert len(_coordinators()) == 1
        assert _cards() == [card]


class TestWhenTheConversationCannotBeOpened:
    def test_a_failed_dispatch_raises_the_start_or_skip_card_as_before_and_applies_the_row_once(self) -> None:
        card = _mirrored_card()
        _answer(card, "refine")

        with patch(
            "teatree.loop.slack_answer.coordinator_route.start_coordinator_task", side_effect=RuntimeError("no session")
        ):
            assert gate.apply_answers() == 1

        assert _coordinators() == []
        card.refresh_from_db()
        assert card.applied_at is not None
        assert gate.REFINE_PENDING_KEY not in card.evidence
        follow_up = _cards()[-1]
        assert follow_up.pk != card.pk
        assert "Refinement is not automated yet" in follow_up.evidence["why"]
        assert gate.apply_answers() == 0
        assert len(_cards()) == 2

    def test_a_card_never_posted_on_slack_gets_the_start_or_skip_card(self) -> None:
        card = with_recorded_refine(_card_for(1))
        _answer(card, "refine")

        assert gate.apply_answers() == 1

        assert _coordinators() == []
        assert len(_cards()) == 2

    def test_a_refine_the_policy_gave_dispatches_nothing(self) -> None:
        card = _mirrored_card()
        _answer(card, "refine", via=DeferredQuestion.ResolvedVia.POLICY)

        assert gate.apply_answers() == 0

        assert _coordinators() == []
        assert _cards() == [card]


class TestHisRepliesInTheCardThread:
    def test_his_answer_to_the_draft_reaches_the_coordinator_and_not_the_closed_card_note(self) -> None:
        card = with_recorded_refine(_card_for(1))
        assert card.mark_mirrored(channel="D1", slack_ts="100.0")
        _answer(card, "refine")
        DeferredQuestionAudit.objects.create(question=card, action="answered", resolver_id="slack:U0OWNER")
        gate.apply_answers()
        [first] = _coordinators()
        assert first.slack_answer_context()["asker_level"] == AskerLevel.ADMIN
        Task.objects.filter(pk=first.pk).update(status=Task.Status.COMPLETED)
        backend = RecordingBackend()
        backend.message_meta["100.0"] = {"ts": "100.0", "thread_ts": "100.0", "text": "Start working on it?"}
        _owner_message("yes, apply this description", backend, thread_ts="100.0")

        with patch(
            "teatree.loop.slack_answer.session_routing.LiveClient",
            return_value=MagicMock(unreachable={}, sessions=MagicMock(return_value=[])),
        ):
            _cycle(backend)

        assert backend.replies == []
        follow_up = Task.objects.filter(phase=COORDINATING_PHASE).exclude(pk=first.pk).get()
        assert follow_up.ticket_id == first.ticket_id
        assert follow_up.parent_task_id == first.pk
        assert "yes, apply this description" in follow_up.execution_reason


_SECOND_CARD_TS = "1800000000.000200"


class TestTheLiveCoordinatorTakesTheRefine:
    def live_resident(self) -> tuple[Task, Mock]:
        _refined_by_the_owner(1)
        gate.apply_answers()
        [resident] = _coordinators()
        Task.objects.filter(pk=resident.pk).update(status=Task.Status.CLAIMED)
        client = Mock(unreachable={})
        client.sessions.return_value = [{"task": resident.pk, "ticket": resident.ticket_id, "state": "idle"}]
        client.follow_up.return_value = {"outcome": "accepted_new_turn", "code": None, "accepted_at": "now"}
        return resident, client

    def test_the_idle_resident_takes_it_as_a_turn_answered_in_the_card_thread_and_no_task_starts(self) -> None:
        resident, client = self.live_resident()
        card = _refined_by_the_owner(2, card_ts=_SECOND_CARD_TS)

        with patch("teatree.loop.slack_answer.coordinator_route.LiveClient", return_value=client):
            gate.apply_answers()

        assert [task.pk for task in _coordinators()] == [resident.pk]
        (_task, turn), kwargs = client.follow_up.call_args
        assert "apply this description?" in turn
        assert _url(2) in turn
        card.refresh_from_db()
        assert card.evidence[gate.REFINE_PENDING_KEY]["task"] == resident.pk
        backend = RecordingBackend(message_meta={_SECOND_CARD_TS: {"ts": _SECOND_CARD_TS}})
        envelope = json.dumps({"summary": "turn", "answer": {"text": "Here is the draft."}})
        with patch("teatree.core.backend_factory.messaging_from_overlay", return_value=backend):
            assert deliver_turn_answer(resident, envelope, kwargs["command_id"])
        assert backend.replies == [(_DM, _SECOND_CARD_TS, "Here is the draft.")]
        assert SessionCommand.objects.get(command_id=kwargs["command_id"]).task_id == resident.pk

    @pytest.mark.parametrize("legacy", [False, True])
    def test_an_interrupted_send_retries_the_same_order(self, *, legacy: bool) -> None:
        resident, client = self.live_resident()
        client.sessions.return_value[0]["state"] = "busy"
        client.follow_up.side_effect = [
            SystemExit("sender stopped before delivery"),
            {"outcome": SessionCommand.QUEUED_FOR_NEXT_TURN, "code": None, "accepted_at": "now"},
        ]
        card = _refined_by_the_owner(2, card_ts=_SECOND_CARD_TS)
        with patch("teatree.loop.slack_answer.coordinator_route.LiveClient", return_value=client):
            with pytest.raises(SystemExit, match="sender stopped"):
                gate.apply_answers()
            card.refresh_from_db()
            assert card.applied_at is None
            claim = SessionCommand.objects.get(command_id=client.follow_up.call_args.kwargs["command_id"])
            assert claim.accepted_at == ""
            if legacy:
                SessionCommand.objects.filter(pk=claim.pk).update(outcome=SessionCommand.QUEUED_FOR_NEXT_TURN)
            assert gate.apply_answers() == 1

        assert client.follow_up.call_count == 2
        first, retried = client.follow_up.call_args_list
        assert first.kwargs["command_id"] == retried.kwargs["command_id"]
        assert first.args == retried.args
        assert [task.pk for task in _coordinators()] == [resident.pk]
        card.refresh_from_db()
        assert card.evidence[gate.REFINE_PENDING_KEY]["task"] == resident.pk

    def test_a_started_turn_confirms_the_order_when_the_transport_loses_its_receipt(self) -> None:
        resident, client = self.live_resident()
        client.sessions.return_value[0]["state"] = "busy"
        card = _refined_by_the_owner(2, card_ts=_SECOND_CARD_TS)

        def start_then_lose_receipt(_task: int, _text: str, *, command_id: str, wait: float) -> None:
            start_queued_turn(resident, command_id)
            raise LiveDeliveryUnknownError

        client.follow_up.side_effect = start_then_lose_receipt
        with patch("teatree.loop.slack_answer.coordinator_route.LiveClient", return_value=client):
            assert gate.apply_answers() == 1
            assert gate.apply_answers() == 0

        command = SessionCommand.objects.get(command_id=client.follow_up.call_args.kwargs["command_id"])
        assert command.outcome == "accepted_new_turn"
        assert [task.pk for task in _coordinators()] == [resident.pk]
        card.refresh_from_db()
        assert card.evidence[gate.REFINE_PENDING_KEY]["task"] == resident.pk

    def test_a_resident_that_cannot_take_it_leaves_a_task_with_the_whole_brief(self) -> None:
        resident, client = self.live_resident()
        client.follow_up.return_value = {"outcome": "rejected", "code": "backpressure", "accepted_at": None}
        _refined_by_the_owner(2, card_ts=_SECOND_CARD_TS)

        with patch("teatree.loop.slack_answer.coordinator_route.LiveClient", return_value=client):
            gate.apply_answers()

        [started] = [task for task in _coordinators() if task.pk != resident.pk]
        assert "apply this description?" in started.execution_reason
        assert started.execution_reason.count("never an amendment") == 1
