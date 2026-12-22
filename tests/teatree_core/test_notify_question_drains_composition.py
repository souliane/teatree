"""A template-built owner card never reaches the owner's DM: only a model-composed one is posted."""

import datetime as dt
import json
from collections.abc import Iterator
from contextlib import AbstractContextManager
from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase
from django.utils import timezone

from teatree.agents.harness_registry import UnknownHarnessError
from teatree.cli.doctor.checks_escalation import check_escalation_requests
from teatree.core import notify as notify_module
from teatree.core.answering.escalation import DEADLINE_MINUTES as ESCALATION_DEADLINE_MINUTES
from teatree.core.modelkit.question_card import QuestionCard
from teatree.core.models import DeferredQuestion, Task
from teatree.core.models.owner_card_recording import OVERLAY_KEY
from teatree.core.notify_question_drains import (
    drain_deferred_questions,
    drain_unmirrored_deferred_questions,
    reask_escalated_questions,
)
from teatree.core.owner_dm.question_delivery_hold import delivery_hold
from teatree.llm.credentials import CredentialError
from teatree.loop.owner_card_composer import MAX_COMPOSE_FAILURES, ModelTurnError
from teatree.loop.scanners.deferred_question_poster import DeferredQuestionPosterScanner
from tests._owner_channel import ARCHITECTURE_CARD, OWNER_CARD, admin_channel_set
from tests.teatree_agents.test_coordinator_escalation import _standing_coordinator

_QUESTION = "Should the factory go ahead with the change you were shown?"
_WHY = "Only you can say whether this changes how the factory behaves."


def _backend() -> MagicMock:
    backend = MagicMock()
    backend.open_dm.return_value = "D-USER"
    backend.post_message.return_value = {"ok": True, "ts": "1700000000.000000"}
    backend.get_permalink.return_value = "https://acme.slack.com/archives/D-USER/p1700000000000000"
    return backend


def _model_answer(_facts: str, **_kwargs: object) -> str:
    return json.dumps({"decide": "ask", "reason": "needs them", "question": _QUESTION, "why": _WHY})


class TestAnUncomposedCardIsNeverPosted(TestCase):
    def test_the_poster_drain_leaves_a_template_card_unposted(self) -> None:
        DeferredQuestion.record("Template question?", dedupe_marker="t:1", card=OWNER_CARD)
        backend = _backend()

        delivered, total = drain_unmirrored_deferred_questions(user_id="U_ME", backend=backend)

        assert (delivered, total) == (0, 0)
        backend.post_message.assert_not_called()

    def test_a_composed_card_is_posted(self) -> None:
        DeferredQuestion.record("Template question?", dedupe_marker="t:1", card=OWNER_CARD, composed=True)
        backend = _backend()

        delivered, _total = drain_unmirrored_deferred_questions(user_id="U_ME", backend=backend)

        assert delivered == 1

    def test_the_resurface_drain_leaves_a_template_card_unposted(self) -> None:
        DeferredQuestion.record("Template question?", dedupe_marker="t:1", card=OWNER_CARD)
        backend = _backend()

        delivered, _total = drain_deferred_questions(user_id="U_ME", backend=backend)

        assert delivered == 0
        backend.post_message.assert_not_called()

    def test_the_scanner_words_a_template_card_then_posts_the_model_text(self) -> None:
        row = DeferredQuestion.record("Template question?", dedupe_marker="t:1", card=OWNER_CARD)
        backend = _backend()

        with patch("teatree.loop.owner_card_composer._model_turn", _model_answer):
            signals = DeferredQuestionPosterScanner(backend=backend, user_id="U_ME").scan()

        assert [signal.kind for signal in signals] == ["deferred_question.mirrored"]
        row.refresh_from_db()
        assert row.slack_ts
        posted = backend.post_message.call_args
        assert _QUESTION in json.dumps(posted.args) + json.dumps(posted.kwargs, default=str)
        assert "Template question?" not in json.dumps(posted.kwargs, default=str)

    def test_the_scanner_posts_nothing_when_the_model_is_unavailable(self) -> None:
        row = DeferredQuestion.record("Template question?", dedupe_marker="t:1", card=OWNER_CARD)
        backend = _backend()

        with patch("teatree.loop.owner_card_composer._model_turn", return_value=None):
            signals = DeferredQuestionPosterScanner(backend=backend, user_id="U_ME").scan()

        assert signals == []
        backend.post_message.assert_not_called()
        row.refresh_from_db()
        assert not row.slack_ts
        assert row.composed_at is None

    def test_the_scanner_dismisses_a_card_the_model_drops(self) -> None:
        row = DeferredQuestion.record("Template question?", dedupe_marker="planning:1:t", card=ARCHITECTURE_CARD)
        backend = _backend()
        drop = json.dumps({"decide": "drop", "reason": "Already settled.", "question": "", "why": ""})

        with patch("teatree.loop.owner_card_composer._model_turn", return_value=drop):
            DeferredQuestionPosterScanner(backend=backend, user_id="U_ME").scan()

        row.refresh_from_db()
        assert row.dismissed_at is not None
        backend.post_message.assert_not_called()

    def test_a_model_lane_error_does_not_keep_an_already_worded_card_from_being_posted(self) -> None:
        worded = DeferredQuestion.record("Worded?", dedupe_marker="t:worded", card=OWNER_CARD, composed=True)
        DeferredQuestion.record("Template question?", dedupe_marker="t:template", card=OWNER_CARD)
        backend = _backend()

        with patch(
            "teatree.loop.owner_card_composer._model_turn", side_effect=UnknownHarnessError("no harness registered")
        ):
            signals = DeferredQuestionPosterScanner(backend=backend, user_id="U_ME").scan()

        assert [signal.kind for signal in signals] == ["deferred_question.mirrored"]
        worded.refresh_from_db()
        assert worded.slack_ts

    def test_even_a_crash_in_the_composer_itself_still_posts_the_worded_cards(self) -> None:
        worded = DeferredQuestion.record("Worded?", dedupe_marker="t:worded", card=OWNER_CARD, composed=True)
        backend = _backend()

        with patch("teatree.loop.owner_card_composer.compose_pending", side_effect=RuntimeError("boom")):
            DeferredQuestionPosterScanner(backend=backend, user_id="U_ME").scan()

        worded.refresh_from_db()
        assert worded.slack_ts

    def test_a_card_posted_before_the_gate_existed_is_worded_then_bumped_with_the_new_text(self) -> None:
        row = _mirrored_three_hours_ago(composed=False)
        backend = _backend()

        with patch("teatree.loop.owner_card_composer._model_turn", _model_answer):
            DeferredQuestionPosterScanner(backend=backend, user_id="U_ME").scan()
        with patch.object(notify_module, "messaging_from_overlay", return_value=backend):
            bumped, _candidates = reask_escalated_questions(user_id="U_ME", backend=backend)

        row.refresh_from_db()
        assert row.composed_at is not None
        assert bumped == 1


def _mirrored_three_hours_ago(
    *, composed: bool, marker: str = "t:1", hours: int = 3, card: QuestionCard = OWNER_CARD
) -> DeferredQuestion:
    posted_at = timezone.now() - dt.timedelta(hours=hours)
    row = DeferredQuestion.record(
        "Template question?",
        dedupe_marker=marker,
        card=card,
        composed=composed,
        slack_channel="D-USER",
        slack_ts=f"{posted_at.timestamp():.6f}",
    )
    DeferredQuestion.objects.filter(pk=row.pk).update(created_at=posted_at)
    return row


class TestTheReaskBumpNeedsComposedText(TestCase):
    def test_a_template_card_is_never_bumped(self) -> None:
        _mirrored_three_hours_ago(composed=False)
        backend = _backend()

        with patch.object(notify_module, "messaging_from_overlay", return_value=backend):
            bumped, _candidates = reask_escalated_questions(user_id="U_ME", backend=backend)

        assert bumped == 0
        backend.post_message.assert_not_called()

    def test_a_composed_card_is_still_bumped(self) -> None:
        _mirrored_three_hours_ago(composed=True)
        backend = _backend()

        with patch.object(notify_module, "messaging_from_overlay", return_value=backend):
            bumped, _candidates = reask_escalated_questions(user_id="U_ME", backend=backend)

        assert bumped == 1


class TestRecordStampsOnlyComposedText(TestCase):
    def test_a_recorded_card_is_not_composed_by_default(self) -> None:
        assert DeferredQuestion.record("Q?", dedupe_marker="t:1", card=OWNER_CARD).composed_at is None

    def test_the_composers_recorder_stamps_it(self) -> None:
        row = DeferredQuestion.record("Q?", dedupe_marker="t:1", card=OWNER_CARD, composed=True)

        assert row.composed_at is not None
        assert row.composed_at <= timezone.now()


def _verdict(**fields: str) -> str:
    return json.dumps({"decide": "ask", "reason": "needs them", "question": _QUESTION, "why": _WHY, **fields})


def _scan(backend: MagicMock, turn: object, passes: int = MAX_COMPOSE_FAILURES + 1) -> None:
    with patch("teatree.loop.owner_card_composer._model_turn", turn):
        for _ in range(passes):
            DeferredQuestionPosterScanner(backend=backend, user_id="U_ME").scan()


def _raise(error: Exception) -> MagicMock:
    return MagicMock(side_effect=error)


class TestAVerdictToInvestigateHoldsTheCardInsteadOfFallingBack(TestCase):
    def test_a_card_left_unchecked_or_handing_the_admin_a_manual_step_is_never_posted(self) -> None:
        for field, verdict in (("manual_step", "find the customer handle"), ("unchecked", "whether the fix is merged")):
            with self.subTest(field):
                row = DeferredQuestion.record("Template question?", dedupe_marker=f"t:{field}", card=ARCHITECTURE_CARD)
                backend, turn = _backend(), MagicMock(return_value=_verdict(**{field: verdict}))

                _scan(backend, turn)

                backend.post_message.assert_not_called()
                row.refresh_from_db()
                assert row.composed_at is None
                assert "composition_fallback" not in row.evidence
                assert "composition_failures" not in row.evidence
                assert turn.call_count == 1
                assert "checks it first" in delivery_hold(row)
                assert verdict not in delivery_hold(row)

    def test_a_model_lane_that_is_down_still_posts_the_recorded_wording(self) -> None:
        lane_down = {
            "no answer": MagicMock(return_value=None),
            "not json": MagicMock(return_value="Sure, here you go"),
            "text the card checks reject": MagicMock(return_value=_verdict(question="Should I retry ticket 5687 now?")),
            "turn error": _raise(ModelTurnError("error_result: not_logged_in")),
            "refused credential": _raise(CredentialError("no key")),
            "lane error": _raise(LookupError("no harness is registered")),
        }
        for case, turn in lane_down.items():
            with self.subTest(case):
                row = DeferredQuestion.record("Template question?", dedupe_marker=f"t:{case}", card=OWNER_CARD)
                backend = _backend()

                _scan(backend, turn)

                backend.post_message.assert_called_once()
                row.refresh_from_db()
                assert row.slack_ts
                assert row.evidence["composition_fallback"] is True
                assert turn.call_count == MAX_COMPOSE_FAILURES

    def test_a_card_that_counted_its_verdicts_before_is_not_posted_in_its_recorded_wording(self) -> None:
        row = DeferredQuestion.record("Template question?", dedupe_marker="t:legacy", card=ARCHITECTURE_CARD)
        backend, turn = _backend(), MagicMock(return_value=_verdict(manual_step="find the customer handle"))
        _scan(backend, turn, passes=1)
        row.refresh_from_db()
        DeferredQuestion.objects.filter(pk=row.pk).update(
            evidence={**row.evidence, "composition_failures": MAX_COMPOSE_FAILURES}
        )

        _scan(backend, turn, passes=2)

        backend.post_message.assert_not_called()
        assert turn.call_count == 1
        assert DeferredQuestion.objects.get(pk=row.pk).composed_at is None

    def test_held_cards_do_not_keep_a_fresh_card_from_its_wording(self) -> None:
        for index in range(2):
            DeferredQuestion.record("Template question?", dedupe_marker=f"t:held{index}", card=ARCHITECTURE_CARD)
        held = _verdict(manual_step="find the customer handle")
        _scan(_backend(), MagicMock(return_value=held), passes=1)
        fresh = DeferredQuestion.record("Template question?", dedupe_marker="t:fresh", card=OWNER_CARD)

        _scan(_backend(), _model_answer, passes=1)

        fresh.refresh_from_db()
        assert fresh.slack_ts
        assert "composition_fallback" not in fresh.evidence

    def test_a_card_already_sent_in_its_recorded_wording_after_a_verdict_is_not_asked_again(self) -> None:
        stale = _mirrored_three_hours_ago(composed=False, card=ARCHITECTURE_CARD)
        worded = _mirrored_three_hours_ago(composed=False, marker="t:2", hours=4, card=ARCHITECTURE_CARD)
        _scan(_backend(), MagicMock(return_value=_verdict(manual_step="find the customer handle")), passes=1)
        for row, fallback in ((stale, {"composition_fallback": True}), (worded, {})):
            row.refresh_from_db()
            DeferredQuestion.objects.filter(pk=row.pk).update(
                evidence={**row.evidence, "composed_question": row.question, **fallback}, composed_at=timezone.now()
            )
        backend = _backend()

        with patch.object(notify_module, "messaging_from_overlay", return_value=backend):
            reasked = reask_escalated_questions(user_id="U_ME", backend=backend)
            resurfaced = drain_deferred_questions(user_id="U_ME", backend=backend)

        assert (reasked, resurfaced) == ((1, 1), (1, 1))


_OVERLAY = "acme"


def _for_the_factory_to_check(card: QuestionCard, marker: str) -> DeferredQuestion:
    return DeferredQuestion.record(
        "Template question?", dedupe_marker=marker, card=card, private_context={OVERLAY_KEY: _OVERLAY}
    )


def _checks_queued(row: DeferredQuestion) -> int:
    return Task.objects.filter(execution_reason__contains=f"card-check:{row.pk}:").count()


def _later(minutes: int) -> AbstractContextManager[object]:
    return patch("django.utils.timezone.now", return_value=timezone.now() + dt.timedelta(minutes=minutes))


_HELD = _verdict(manual_step="find the customer handle")
_UNCHECKED = _verdict(unchecked="whether the fix is already merged")


class TestAHeldCardGoesToTheCoordinator(TestCase):
    @pytest.fixture(autouse=True)
    def _inject_fixtures(self, capsys: pytest.CaptureFixture[str]) -> None:
        self._capsys = capsys

    def _doctor(self) -> str:
        self._capsys.readouterr()
        assert check_escalation_requests() is False
        return self._capsys.readouterr().out

    def test_a_card_that_hands_him_a_step_goes_to_the_coordinator_to_do_it_and_is_never_sent(self) -> None:
        coordinator = _standing_coordinator(_OVERLAY)
        rows = [
            _for_the_factory_to_check(card, f"t:step{index}")
            for index, card in enumerate((ARCHITECTURE_CARD, OWNER_CARD))
        ]
        backend = _backend()

        _scan(backend, MagicMock(return_value=_HELD))
        with _later(ESCALATION_DEADLINE_MINUTES + 1):
            _scan(backend, MagicMock(return_value=_HELD), passes=2)

        backend.post_message.assert_not_called()
        out = self._doctor()
        for row in rows:
            assert _checks_queued(row) == 1
            brief = Task.objects.get(execution_reason__contains=f"card-check:{row.pk}:")
            assert brief.parent_task_id == coordinator.pk
            assert "yourself" in brief.execution_reason
            assert "questions dismiss" not in brief.execution_reason
            assert f"owner card {row.pk} is held" in out

    def test_a_card_left_unchecked_reaches_him_on_any_decision_once_the_deadline_passes(self) -> None:
        _standing_coordinator(_OVERLAY)
        rows = [
            _for_the_factory_to_check(card, f"t:unchecked{index}")
            for index, card in enumerate((ARCHITECTURE_CARD, OWNER_CARD))
        ]
        backend = _backend()

        _scan(backend, MagicMock(return_value=_UNCHECKED), passes=2)
        backend.post_message.assert_not_called()
        with _later(ESCALATION_DEADLINE_MINUTES + 1):
            _scan(backend, MagicMock(return_value=_UNCHECKED), passes=1)

        assert backend.post_message.call_count == len(rows)
        for row in rows:
            row.refresh_from_db()
            assert row.slack_ts
            assert row.evidence["composition_released"] is True
            assert _checks_queued(row) == 1

    def test_with_no_coordinator_a_card_left_unchecked_still_goes_out_after_the_deadline(self) -> None:
        unchecked = _for_the_factory_to_check(ARCHITECTURE_CARD, "t:unchecked")
        step = _for_the_factory_to_check(ARCHITECTURE_CARD, "t:step")
        backend = _backend()

        _scan(backend, MagicMock(side_effect=[_UNCHECKED, _HELD]), passes=1)
        with _later(ESCALATION_DEADLINE_MINUTES + 1):
            _scan(backend, MagicMock(return_value=_HELD), passes=2)

        unchecked.refresh_from_db()
        step.refresh_from_db()
        assert unchecked.slack_ts
        assert not step.slack_ts
        out = self._doctor()
        assert f"owner card {step.pk} is held" in out
        assert f"owner card {unchecked.pk} is held" not in out

    def test_a_card_held_again_goes_to_a_coordinator_again(self) -> None:
        _standing_coordinator(_OVERLAY)
        row = _for_the_factory_to_check(ARCHITECTURE_CARD, "t:again")
        _scan(_backend(), MagicMock(return_value=_HELD), passes=1)
        first = DeferredQuestion.objects.get(pk=row.pk).evidence["composition_handed"]["task"]
        Task.objects.filter(pk=first).update(status=Task.Status.COMPLETED)
        stored = DeferredQuestion.objects.get(pk=row.pk)
        DeferredQuestion.objects.filter(pk=row.pk).update(
            evidence={key: value for key, value in stored.evidence.items() if not key.startswith("compos")}
        )

        _scan(_backend(), MagicMock(return_value=_HELD), passes=1)

        second = DeferredQuestion.objects.get(pk=row.pk).evidence["composition_handed"]["task"]
        assert second != first
        assert _checks_queued(row) == 2
        assert Task.objects.get(pk=second).status == Task.Status.PENDING

    def test_a_card_sent_before_this_change_is_handed_off_and_asked_again_once_released(self) -> None:
        _standing_coordinator(_OVERLAY)
        row = _mirrored_three_hours_ago(composed=False, card=ARCHITECTURE_CARD)
        earlier = (timezone.now() - dt.timedelta(hours=3)).isoformat()
        DeferredQuestion.objects.filter(pk=row.pk).update(
            evidence={
                **row.evidence,
                "private_context": {OVERLAY_KEY: _OVERLAY},
                "composition_failures": MAX_COMPOSE_FAILURES,
                "composition_error": "the card asks before checking what a tool can read: whether it shipped",
                "composition_failed_at": earlier,
            }
        )
        backend = _backend()

        _scan(backend, MagicMock(return_value=_UNCHECKED), passes=1)
        with patch.object(notify_module, "messaging_from_overlay", return_value=backend):
            bumped, _candidates = reask_escalated_questions(user_id="U_ME", backend=backend)

        assert _checks_queued(row) == 1
        assert DeferredQuestion.objects.get(pk=row.pk).evidence["composition_released"] is True
        assert bumped == 1

    def test_a_card_that_offers_what_no_card_may_stays_held_and_counts_no_failure(self) -> None:
        _standing_coordinator(_OVERLAY)
        row = _for_the_factory_to_check(OWNER_CARD, "t:unpostable")
        backend, turn = _backend(), MagicMock(return_value=_UNCHECKED)
        _scan(backend, turn, passes=1)
        one_option = json.dumps([{"label": "Yes", "description": "I go ahead.", "recommended": True}])
        DeferredQuestion.objects.filter(pk=row.pk).update(options_json=one_option)

        with _later(ESCALATION_DEADLINE_MINUTES + 1):
            _scan(backend, turn, passes=3)
            out = self._doctor()

        backend.post_message.assert_not_called()
        stored = DeferredQuestion.objects.get(pk=row.pk)
        assert stored.composed_at is None
        assert "composition_failures" not in stored.evidence
        assert str(stored.evidence["composition_error"]).startswith("the card asks before checking")
        assert turn.call_count == 1
        assert f"owner card {row.pk} is held" in out
        assert "cannot be sent" in out


@pytest.fixture(autouse=True)
def _admin_channel_set() -> Iterator[None]:
    with admin_channel_set():
        yield
