"""A start card answered in the admin's own words is read by a model; what it cannot read goes to the coordinator."""

import json
import os
import re
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from teatree.agents import one_shot
from teatree.core import notify as notify_module
from teatree.core.answering.appliers import APPLY_FAILED_AUDIT_ACTION, apply_answered
from teatree.core.intake import issue_not_planned
from teatree.core.intake.start_card_options import READ_KEY
from teatree.core.intake.ticket_start_approval import MARKER, Verb, sweep
from teatree.core.issue_hygiene import CloseOutcome
from teatree.core.modelkit.answer_text import ORDER_KEY
from teatree.core.modelkit.question_card import CardOption
from teatree.core.models import DeferredQuestion, DeferredQuestionAudit, Session, Task, Ticket
from teatree.core.models.ticket_start_record import never_start, start_approval
from teatree.llm.credentials import CredentialError
from teatree.loop.question_binding import BoundAnswer, apply_bound_answer
from teatree.loop.question_binding_outcomes import TypedIn
from teatree.loop.slack_answer.card_discussion import hand_card_order
from teatree.loop.slack_answer.orchestration import COORDINATING_PHASE, WorkOrigin
from teatree.owner_asks import option_reading
from teatree.types import AskerLevel
from teatree.utils.env import RUN_TASK_ENV
from teatree.utils.standing_conversation import factory_row_anchor
from tests._owner_channel import ADMIN_CHANNEL, register_slack_person
from tests.teatree_owner_asks.test_owner_expedite import RecordingBackend

pytestmark = pytest.mark.real_start_gate

ADMIN = "U0ADMIN"
CARD_TS = "1700000000.000001"
ON_HOLD_REPLY = "On hold: waiting for more input, so not this year."
HOLD_REASON = "the supplier answers in January"
_NUMBERED = re.compile(r"^(\d+)\. (.+?) - ", re.MULTILINE)


class _Model:
    """The one-shot turn: it picks *label* among the numbered options it is shown, or none."""

    def __init__(self, label: str = "") -> None:
        self.label = label
        self.prompts: list[str] = []

    def __call__(self, prompt: str, spec: object) -> str:
        del spec
        self.prompts.append(prompt)
        numbers = {label: int(number) for number, label in _NUMBERED.findall(prompt)}
        return json.dumps({"option": numbers.get(self.label, 0)})


def _backend() -> MagicMock:
    backend = MagicMock()
    backend.open_dm.return_value = ADMIN_CHANNEL
    backend.post_message.return_value = {"ok": True, "ts": "1700000000.000099"}
    backend.get_permalink.return_value = "https://acme.slack.com/archives/C0ADMINCARDS/p1700000000000099"
    return backend


def _cards(ticket: Ticket) -> list[DeferredQuestion]:
    return list(DeferredQuestion.objects.filter(dedupe_marker__startswith=f"{MARKER}{ticket.pk}:").order_by("pk"))


def _resident_coordinator(overlay: str) -> Task:
    """The coordinator that ran before on the factory's standing conversation; a non-live message resumes it."""
    row, _created = Ticket.objects.get_or_create(
        issue_url=factory_row_anchor(overlay=overlay, phase=COORDINATING_PHASE),
        defaults={"overlay": overlay, "role": Ticket.Role.AUTHOR},
    )
    session = Session.objects.create(ticket=row, agent_id=COORDINATING_PHASE)
    return Task.objects.create(ticket=row, session=session, phase=COORDINATING_PHASE, status=Task.Status.COMPLETED)


def _handed(card: DeferredQuestion) -> list[Task]:
    return list(Task.objects.filter(phase=COORDINATING_PHASE, execution_reason__contains=f"start card #{card.pk}"))


class TestAStartCardAnsweredInWords(TestCase):
    def setUp(self) -> None:
        register_slack_person(ADMIN, superuser=True)
        self.backend = _backend()
        self.enterContext(patch.object(notify_module, "messaging_from_overlay", return_value=self.backend))
        self.enterContext(patch("teatree.core.send_proxy._safe_allowlist_check", return_value=True))
        self.enterContext(patch.object(notify_module, "resolve_user_id", return_value=ADMIN))
        self.enterContext(
            patch(
                "teatree.ticket_intake.intake_refine_dispatch.messaging_from_overlay", return_value=RecordingBackend()
            )
        )
        self.enterContext(
            patch.object(
                option_reading, "turn_cooldown", option_reading.TurnCooldown(option_reading.TURN_COOLDOWN_SECONDS)
            )
        )
        self.ticket = Ticket.objects.create(
            issue_url="https://gitlab.com/team/repo/-/issues/96",
            overlay="t3-teatree",
            role=Ticket.Role.AUTHOR,
            repos=["reports"],
            short_description="Export the yearly report",
        )
        sweep()
        self.resident = _resident_coordinator(self.ticket.overlay)
        [self.card] = _cards(self.ticket)
        DeferredQuestion.objects.filter(pk=self.card.pk).update(slack_channel=ADMIN_CHANNEL, slack_ts=CARD_TS)
        self.card.refresh_from_db()

    def _answer(self, text: str, model: _Model) -> None:
        with patch.object(one_shot, "run_one_shot_strict", side_effect=model):
            assert apply_bound_answer(
                BoundAnswer(question=self.card, answer=text, answered_by=ADMIN, typed_in=TypedIn.CHAT)
            )
        self.card.refresh_from_db()
        self.ticket.refresh_from_db()

    def test_the_card_offers_on_hold(self) -> None:
        assert Verb.ON_HOLD in [option.label for option in CardOption.parse_all(self.card.options_json)]

    def test_a_reply_that_the_customer_holds_the_ticket_puts_it_on_hold_and_nothing_asks_again(self) -> None:
        model = _Model(Verb.ON_HOLD)

        self._answer(ON_HOLD_REPLY, model)
        sweep()
        sweep()

        [prompt] = model.prompts
        for shown in (self.card.question, ON_HOLD_REPLY, *(verb.value for verb in Verb if verb is not Verb.REFINE)):
            assert shown in prompt
        assert self.ticket.state == Ticket.State.ON_HOLD
        assert self.ticket.extra["held_from"] == Ticket.State.NOT_STARTED
        assert self.ticket.extra["hold"]["by"] == f"slack:{ADMIN}"
        assert ON_HOLD_REPLY not in json.dumps(self.ticket.extra)
        assert (self.card.answer_text, self.card.applied_at is not None) == (ON_HOLD_REPLY, True)
        assert start_approval(self.ticket) is None
        assert len(_cards(self.ticket)) == 1
        assert not Task.objects.filter(ticket=self.ticket).exists()

    def test_an_unclear_reply_goes_to_the_coordinator_once_and_is_never_asked_again(self) -> None:
        model = _Model()

        self._answer("maybe after lunch", model)
        sweep()
        sweep()
        with patch.object(one_shot, "run_one_shot_strict", side_effect=model):
            apply_answered()

        assert len(model.prompts) == 1
        [task] = _handed(self.card)
        assert task.parent_task_id == self.resident.pk
        assert self.ticket.issue_url in task.execution_reason
        assert "maybe after lunch" in task.execution_reason
        assert f"ticket_transition {self.ticket.pk} put_on_hold" in task.execution_reason
        assert (self.card.applied_at is not None, self.card.evidence[ORDER_KEY]) == (True, task.pk)
        assert len(_cards(self.ticket)) == 1
        assert self.ticket.state == Ticket.State.NOT_STARTED
        assert never_start(self.ticket) is None
        assert self.backend.post_message.call_args_list == []

    def test_words_no_coordinator_takes_are_handed_on_a_later_pass_without_a_second_model_turn(self) -> None:
        Task.objects.filter(pk=self.resident.pk).delete()
        model = _Model()

        self._answer("maybe after lunch", model)

        assert _handed(self.card) == []
        assert (self.card.applied_at, ORDER_KEY in self.card.evidence, self.card.evidence[READ_KEY]) == (
            None,
            False,
            "",
        )
        resident = _resident_coordinator(self.ticket.overlay)
        with patch.object(one_shot, "run_one_shot_strict", side_effect=model):
            apply_answered()

        assert len(model.prompts) == 1
        [task] = _handed(self.card)
        assert task.parent_task_id == resident.pk
        assert len(_cards(self.ticket)) == 1

    def test_with_the_models_credential_refused_the_reply_goes_to_the_coordinator(self) -> None:
        with patch.object(one_shot, "run_one_shot_strict", side_effect=CredentialError("no key for the model")):
            assert apply_bound_answer(
                BoundAnswer(question=self.card, answer="maybe after lunch", answered_by=ADMIN, typed_in=TypedIn.CHAT)
            )
        self.card.refresh_from_db()
        sweep()

        [task] = _handed(self.card)
        assert task.parent_task_id == self.resident.pk
        assert self.card.evidence[ORDER_KEY] == task.pk
        assert len(_cards(self.ticket)) == 1

    def test_a_reply_that_starts_with_hold_on_is_read_by_the_model(self) -> None:
        model = _Model(Verb.NOT_NOW)

        self._answer("hold on, I need to ask the customer first", model)

        assert len(model.prompts) == 1
        assert self.ticket.state == Ticket.State.NOT_STARTED
        assert self.card.evidence[READ_KEY] == Verb.NOT_NOW

    def test_a_release_after_the_coordinator_held_the_ticket_on_his_words_asks_again(self) -> None:
        self._answer("maybe after lunch", _Model())
        assert _handed(self.card)
        call_command("ticket", "transition", self.ticket.pk, "put_on_hold", reason=HOLD_REASON)
        sweep()
        assert [card.is_pending for card in _cards(self.ticket)] == [False]

        call_command("ticket", "transition", self.ticket.pk, "release_hold")
        sweep()

        assert [card.is_pending for card in _cards(self.ticket)] == [False, True]

    def test_a_release_after_an_order_in_the_cards_thread_asks_again(self) -> None:
        assert self.card.apply_answer(ON_HOLD_REPLY, resolved_via=DeferredQuestion.ResolvedVia.SLACK) is not None
        origin = WorkOrigin(
            overlay=self.ticket.overlay,
            channel=ADMIN_CHANNEL,
            slack_ts=f"{timezone.now().timestamp():.6f}",
            coalesced_ts=(),
            text=ON_HOLD_REPLY,
            thread_root=CARD_TS,
            level=AskerLevel.ADMIN,
        )

        assert hand_card_order(DeferredQuestion.objects.get(pk=self.card.pk), origin)
        call_command("ticket", "transition", self.ticket.pk, "put_on_hold", reason=HOLD_REASON)
        sweep()
        call_command("ticket", "transition", self.ticket.pk, "release_hold")
        sweep()

        assert [card.is_pending for card in _cards(self.ticket)] == [False, True]

    def test_a_failed_model_turn_keeps_nothing_and_a_later_pass_reads_the_reply_again(self) -> None:
        now = [0.0]
        cooldown = option_reading.TurnCooldown(option_reading.TURN_COOLDOWN_SECONDS, clock=lambda: now[0])
        self.enterContext(patch.object(option_reading, "turn_cooldown", cooldown))
        with patch.object(one_shot, "run_one_shot_strict", return_value=None):
            assert apply_bound_answer(
                BoundAnswer(question=self.card, answer="maybe after lunch", answered_by=ADMIN, typed_in=TypedIn.CHAT)
            )
        waiting = _Model(Verb.YES)
        with patch.object(one_shot, "run_one_shot_strict", side_effect=waiting):
            apply_answered()
        self.card.refresh_from_db()
        assert (self.card.applied_at, READ_KEY in self.card.evidence, _handed(self.card)) == (None, False, [])
        assert waiting.prompts == []
        assert not DeferredQuestionAudit.objects.filter(question=self.card, action=APPLY_FAILED_AUDIT_ACTION).exists()

        now[0] += option_reading.TURN_COOLDOWN_SECONDS
        model = _Model(Verb.ON_HOLD)
        with patch.object(one_shot, "run_one_shot_strict", side_effect=model):
            apply_answered()

        self.card.refresh_from_db()
        self.ticket.refresh_from_db()
        assert len(model.prompts) == 1
        assert (self.ticket.state, self.card.evidence[READ_KEY]) == (Ticket.State.ON_HOLD, Verb.ON_HOLD)
        assert _handed(self.card) == []

    def test_a_yes_with_a_condition_is_read_by_the_model_and_starts_nothing(self) -> None:
        model = _Model(Verb.NOT_NOW)

        self._answer("yes, but only after the customer confirms in January", model)

        assert len(model.prompts) == 1
        assert (start_approval(self.ticket), self.card.evidence[READ_KEY]) == (None, Verb.NOT_NOW)
        assert not Task.objects.filter(ticket=self.ticket).exists()

    def test_a_second_reader_on_a_stale_copy_of_the_card_keeps_the_first_reading(self) -> None:
        assert self.card.apply_answer("perhaps after the audit", resolved_via=DeferredQuestion.ResolvedVia.SLACK)
        stale, fresh = (DeferredQuestion.objects.get(pk=self.card.pk) for _ in range(2))
        first, second = _Model(Verb.YES), _Model(Verb.NOT_NOW)

        with patch.object(one_shot, "run_one_shot_strict", side_effect=first):
            assert Verb.read(fresh) is Verb.YES
        with patch.object(one_shot, "run_one_shot_strict", side_effect=second):
            assert Verb.read(stale) is Verb.YES

        assert (len(first.prompts), second.prompts) == (1, [])
        assert DeferredQuestion.objects.get(pk=self.card.pk).evidence[READ_KEY] == Verb.YES

    def test_a_never_the_model_reads_ignores_the_ticket_and_closes_its_issue(self) -> None:
        closed: list[str] = []

        def close(*, host: object, issue_url: str, close: object) -> CloseOutcome:
            del host, close
            closed.append(issue_url)
            return CloseOutcome(kind="closed", issue_url=issue_url)

        provider = SimpleNamespace(get_code_host_for_url=lambda overlay, url: object())
        self.enterContext(patch.object(issue_not_planned, "get_backend_provider", return_value=provider))
        self.enterContext(patch.object(issue_not_planned, "close_with_rationale", side_effect=close))
        model = _Model(Verb.NEVER)

        self._answer("the customer dropped it, we will not build this", model)
        sweep()

        self.ticket.refresh_from_db()
        assert len(model.prompts) == 1
        assert self.ticket.state == Ticket.State.IGNORED
        assert never_start(self.ticket)["issue_closed"] == "closed"
        assert closed == [self.ticket.issue_url]

    def test_a_plain_yes_starts_the_ticket_without_a_model_call(self) -> None:
        model = _Model(Verb.NEVER)

        self._answer("yes", model)

        assert model.prompts == []
        assert start_approval(self.ticket) is not None
        assert Task.objects.get(ticket=self.ticket).phase == "planning"

    def test_a_tapped_on_hold_needs_no_model_and_the_release_asks_again(self) -> None:
        model = _Model(Verb.YES)
        self._answer(Verb.ON_HOLD, model)
        assert model.prompts == []
        assert self.ticket.state == Ticket.State.ON_HOLD
        sweep()
        assert len(_cards(self.ticket)) == 1

        call_command("ticket", "transition", self.ticket.pk, "release_hold")
        sweep()

        self.ticket.refresh_from_db()
        assert self.ticket.state == Ticket.State.NOT_STARTED
        assert "hold" not in self.ticket.extra
        assert [card.is_pending for card in _cards(self.ticket)] == [False, True]

    def test_a_hold_from_the_cli_withdraws_the_pending_card_and_its_release_asks_again(self) -> None:
        with patch.dict(os.environ, {RUN_TASK_ENV: "4242"}):
            call_command("ticket", "transition", self.ticket.pk, "put_on_hold", reason=HOLD_REASON)
        sweep()

        self.ticket.refresh_from_db()
        assert (self.ticket.extra["hold"]["reason"], self.ticket.extra["hold"]["by"]) == (HOLD_REASON, "task:4242")
        assert [card.is_pending for card in _cards(self.ticket)] == [False]

        call_command("ticket", "transition", self.ticket.pk, "release_hold")
        sweep()

        assert [card.is_pending for card in _cards(self.ticket)] == [False, True]

    def test_an_answer_settled_elsewhere_with_words_that_start_with_hold_asks_nothing_again(self) -> None:
        DeferredQuestion.objects.filter(pk=self.card.pk).update(
            answer_text="hold on, the customer has not answered yet",
            answered_at=timezone.now(),
            applied_at=timezone.now(),
        )

        sweep()

        assert [card.is_pending for card in _cards(self.ticket)] == [False]
        self.ticket.refresh_from_db()
        assert self.ticket.state == Ticket.State.NOT_STARTED
