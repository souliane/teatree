import logging
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from unittest.mock import MagicMock, patch

import pytest
from django.contrib.auth import get_user_model

from teatree.agents import one_shot
from teatree.core import notify as notify_module
from teatree.core.modelkit.card_subject import CardSubject
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import CardOption, QuestionCard
from teatree.core.models import DeferredQuestion, DmContext, OperatorIdentity, PendingChatInjection, Session, Ticket
from teatree.core.notify_question_drains import drain_unmirrored_deferred_questions
from teatree.core.notify_targets import resolve_user_id
from teatree.loop.inbound_reading import InboundIntent, InboundReading, ReadingSource
from teatree.loop.question_binding import configured_owner_id, is_question_addressee
from teatree.loop.question_click import answer_from_click
from teatree.loop.scanners import DeferredQuestionPosterScanner
from teatree.loop.scanners.askuserquestion_reply import AskUserQuestionReplyScanner
from teatree.loop.slack_answer.cycle import run_slack_answer_cycle
from teatree.owner_asks import question_answers
from teatree.owner_asks.question_answers import accepted_owner_ids
from tests._admin_channel_kit import ADMIN_CHANNEL
from tests._control_store import ControlStore

pytestmark = pytest.mark.django_db

_OWNER = "U0DEMOOWNER"
_BACKEND_OWNER = "U0BACKENDID"
_STRANGER = "U0DEMOSTRANGER"
_OVERLAY_OWNER = {"acme": {"slack_user_id": _OWNER}}
_REQUESTER = "U0DEMOREQUESTER"
_CHANNEL = "D0DEMOOWNER"
_CARD = QuestionCard(
    about=CardSubject.factory("The widget rollout plan"),
    decision=AdminDecision.PUBLIC_POST,
    checked=("No standing answer covers it.",),
    blocker="Only the owner can choose.",
    why="The answer changes what the factory does next.",
    options=(CardOption("Yes", "I go ahead.", recommended=True), CardOption("No", "I leave it as it is.")),
)
_LOGGER = "teatree.owner_asks.question_answers"


class _Collect(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


@pytest.fixture(autouse=True)
def _fresh_once_per_process_warning() -> None:
    question_answers.warn_no_owner_id.cache_clear()


@pytest.fixture
def lines() -> Iterator[list[logging.LogRecord]]:
    """Everything the module logs, collected on its own logger so core's lazy log setup cannot drop a line."""
    logger, handler, level = logging.getLogger(_LOGGER), _Collect(), logging.getLogger(_LOGGER).level
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    yield handler.records
    logger.removeHandler(handler)
    logger.setLevel(level)


def _backend(*, user_id: str = "") -> MagicMock:
    backend = MagicMock()
    backend.user_id = user_id
    backend.open_dm.return_value = _CHANNEL
    backend.update_message.return_value = {"ok": True}
    backend.react.return_value = {"ok": True}
    backend.react_routed.return_value = {"ok": True}
    backend.configure_mock(**{"route_token": "self", "_is_self_dm.return_value": True})
    backend.get_permalink.return_value = "https://acme.slack.example/archives/D0DEMOOWNER/p1800000000000100"
    stamps: Iterator[str] = iter(f"1800000000.0001{n:02d}" for n in range(100))
    backend.post_message.side_effect = lambda **_: {"ok": True, "ts": next(stamps)}
    return backend


def _posted(backend: MagicMock, *questions: str) -> list[DeferredQuestion]:
    for number, question in enumerate(questions, start=1):
        DeferredQuestion.record(question, generation=number, card=_CARD, composed=True)
    with patch.object(notify_module, "messaging_from_overlay", return_value=backend):
        drain_unmirrored_deferred_questions(user_id=_OWNER, backend=backend)
    return list(DeferredQuestion.objects.order_by("pk"))


def _as_posted_in_an_admin_dm(*rows: DeferredQuestion) -> list[DeferredQuestion]:
    """*rows* as posted in an admin's chat before admin cards moved to the channel; a typed reply there answers them."""
    # Cards of that era sat in no topic thread.
    DeferredQuestion.objects.filter(pk__in=[row.pk for row in rows]).update(
        slack_channel=_CHANNEL, thread_ts="", topic_key=""
    )
    return list(DeferredQuestion.objects.filter(pk__in=[row.pk for row in rows]).order_by("pk"))


def _tap(row: DeferredQuestion, *, user: str = _OWNER, index: int = 1, **action: str) -> dict[str, object]:
    return {
        "type": "block_actions",
        "user": {"id": user},
        "channel": {"id": row.slack_channel},
        "message": {"ts": row.slack_ts},
        "actions": [
            {
                "type": "button",
                "action_id": f"owner-question-option-{index}",
                "value": str(index),
                "text": {"type": "plain_text", "text": _CARD.options[index - 1].label},
                **action,
            }
        ],
    }


def _reply(
    text: str, *, user: str = _OWNER, thread_ts: str = "", slack_ts: str = "1800000009.000100"
) -> PendingChatInjection:
    row = PendingChatInjection.record(
        channel=_CHANNEL, slack_ts=slack_ts, text=text, context=DmContext(user_id=user, thread_ts=thread_ts)
    )
    assert row is not None
    return row


class _ReadsEverythingAsAnAnswer:
    def __init__(self) -> None:
        self.read: list[str] = []

    def __call__(self, text: str) -> InboundReading:
        self.read.append(text)
        return InboundReading(
            intent=InboundIntent.INSTRUCTION, answerable=False, work_summary="", source=ReadingSource.HEURISTIC
        )


type Drain = Callable[[MagicMock, _ReadsEverythingAsAnAnswer], None]


def _scanner(backend: MagicMock, reader: _ReadsEverythingAsAnAnswer) -> None:
    AskUserQuestionReplyScanner(backend=backend, reader=reader).scan()


def _cycle(backend: MagicMock, reader: _ReadsEverythingAsAnAnswer) -> None:
    run_slack_answer_cycle(messaging_resolver=lambda _overlay: backend, reader=reader)


@pytest.fixture(params=[_scanner, _cycle], ids=["scanner", "cycle"])
def drain(request: pytest.FixtureRequest) -> Drain:
    """The two live consumers of a top-level typed reply; the answer cycle alone consumes a card thread's replies."""
    return request.param


def _taps(lines: list[logging.LogRecord]) -> list[logging.LogRecord]:
    return [line for line in lines if line.getMessage().startswith("owner-question tap")]


def _owner_is(owner: str) -> AbstractContextManager[object]:
    return patch.object(question_answers, "resolve_user_id", return_value=owner)


class TestAnOwnerTapWhenTheBackendHoldsNoOwnerId:
    def test_records_the_option_and_closes_the_card_and_logs_what_it_did(self, lines: list[logging.LogRecord]) -> None:
        backend = _backend()
        [row] = _posted(backend, "Can I ship the widgets?")

        with _owner_is(_OWNER):
            assert answer_from_click(_tap(row), backend=backend)

        row.refresh_from_db()
        assert (row.answer_text, row.resolved_via) == ("Yes", "slack")
        assert all(block["type"] != "actions" for block in backend.update_message.call_args.kwargs["blocks"])
        [line] = _taps(lines)
        assert (line.levelno, line.getMessage().startswith("owner-question tap recorded")) == (logging.INFO, True)
        assert f"question={row.pk} " in line.getMessage()

    def test_does_nothing_once_the_fallback_is_gone(self) -> None:
        backend = _backend()
        [row] = _posted(backend, "Can I ship the widgets?")

        with _owner_is(""):
            assert not answer_from_click(_tap(row), backend=backend)

        row.refresh_from_db()
        assert row.is_pending
        backend.update_message.assert_not_called()

    def test_a_tap_naming_no_user_does_not_match_the_missing_owner(self) -> None:
        backend = _backend()
        [row] = _posted(backend, "Can I ship the widgets?")

        with _owner_is(""):
            assert not answer_from_click(_tap(row, user=""), backend=backend)

        assert DeferredQuestion.objects.get(pk=row.pk).is_pending


class TestTheOverlaysSlackUserIdNamesTheOwner:
    def test_an_owner_tap_records_with_nothing_patched_on_the_resolver(self, control_store: ControlStore) -> None:
        control_store.set_setting("overlays", _OVERLAY_OWNER)
        backend = _backend()
        [row] = _posted(backend, "Can I ship the widgets?")

        assert configured_owner_id(backend) == _OWNER
        assert answer_from_click(_tap(row), backend=backend)

        assert DeferredQuestion.objects.get(pk=row.pk).answer_text == "Yes"

    def test_a_stranger_tap_still_records_nothing(self, control_store: ControlStore) -> None:
        control_store.set_setting("overlays", _OVERLAY_OWNER)
        backend = _backend()
        [row] = _posted(backend, "Can I ship the widgets?")

        assert not answer_from_click(_tap(row, user=_STRANGER), backend=backend)

        assert DeferredQuestion.objects.get(pk=row.pk).is_pending


_EITHER_OWNER_ID = pytest.mark.parametrize("sender", [_OWNER, _BACKEND_OWNER], ids=["delivered-to-id", "backend-id"])


class TestEitherConfiguredOwnerIdAnswers:
    @_EITHER_OWNER_ID
    def test_a_tap_by_either_records_while_the_backend_names_a_different_id(
        self, sender: str, lines: list[logging.LogRecord]
    ) -> None:
        backend = _backend(user_id=_BACKEND_OWNER)
        [row] = _posted(backend, "Can I ship the widgets?")

        with _owner_is(_OWNER):
            assert answer_from_click(_tap(row, user=sender), backend=backend)

        row.refresh_from_db()
        assert (row.answer_text, row.resolved_via) == ("Yes", "slack")
        [line] = _taps(lines)
        assert "tapper_is_owner=True" in line.getMessage()

    @_EITHER_OWNER_ID
    def test_a_reply_by_either_answers_while_the_backend_names_a_different_id(self, drain: Drain, sender: str) -> None:
        backend = _backend(user_id=_BACKEND_OWNER)
        [row] = _as_posted_in_an_admin_dm(*_posted(backend, "Can I ship the widgets?"))
        _reply("2", user=sender)

        with _owner_is(_OWNER):
            drain(backend, _ReadsEverythingAsAnAnswer())

        row.refresh_from_db()
        assert (row.answer_text, row.resolved_via) == ("No", "slack")

    def test_a_stranger_tap_records_nothing_while_both_ids_are_set(self, lines: list[logging.LogRecord]) -> None:
        backend = _backend(user_id=_BACKEND_OWNER)
        [row] = _posted(backend, "Can I ship the widgets?")

        with _owner_is(_OWNER):
            assert not answer_from_click(_tap(row, user=_STRANGER), backend=backend)

        assert DeferredQuestion.objects.get(pk=row.pk).is_pending
        [line] = _taps(lines)
        assert "tap not-the-owner" in line.getMessage()
        assert "tapper_is_owner=False" in line.getMessage()

    def test_a_stranger_reply_answers_nothing_while_both_ids_are_set(self, drain: Drain) -> None:
        backend = _backend(user_id=_BACKEND_OWNER)
        [row] = _as_posted_in_an_admin_dm(*_posted(backend, "Can I ship the widgets?"))
        _reply("1", user=_STRANGER)

        with _owner_is(_OWNER):
            drain(backend, _ReadsEverythingAsAnAnswer())

        assert DeferredQuestion.objects.get(pk=row.pk).is_pending
        backend.update_message.assert_not_called()

    def test_a_tap_naming_no_user_records_nothing_when_only_the_backend_holds_an_id(self) -> None:
        backend = _backend(user_id=_BACKEND_OWNER)
        [row] = _posted(backend, "Can I ship the widgets?")

        with _owner_is(""):
            assert not answer_from_click(_tap(row, user=""), backend=backend)
            assert answer_from_click(_tap(row, user=_BACKEND_OWNER), backend=backend)

        assert DeferredQuestion.objects.get(pk=row.pk).answer_text == "Yes"

    def test_the_backends_owner_still_answers_when_the_resolver_fails(self, drain: Drain) -> None:
        backend = _backend(user_id=_BACKEND_OWNER)
        first, second = _posted(backend, "Can I ship the widgets?", "Can I ship the gadgets?")
        [second] = _as_posted_in_an_admin_dm(second)
        _reply(f"#{second.pk} 1", user=_BACKEND_OWNER)

        with patch.object(question_answers, "resolve_user_id", side_effect=OSError("config store unreadable")):
            assert answer_from_click(_tap(first, user=_BACKEND_OWNER), backend=backend)
            drain(backend, _ReadsEverythingAsAnAnswer())

        assert [DeferredQuestion.objects.get(pk=row.pk).answer_text for row in (first, second)] == ["Yes", "Yes"]

    def test_the_delivered_to_id_matches_nothing_while_the_resolver_fails_and_says_why(
        self, lines: list[logging.LogRecord]
    ) -> None:
        backend = _backend(user_id=_BACKEND_OWNER)
        [row] = _posted(backend, "Can I ship the widgets?")

        with patch.object(question_answers, "resolve_user_id", side_effect=OSError("config store unreadable")):
            assert not answer_from_click(_tap(row, user=_OWNER), backend=backend)

        assert DeferredQuestion.objects.get(pk=row.pk).is_pending
        assert [line for line in lines if line.exc_info is not None]

    def test_the_fallback_is_not_read_while_the_backend_holds_an_id(self) -> None:
        with patch.object(question_answers, "resolve_user_id", side_effect=AssertionError) as resolve:
            assert configured_owner_id(_backend(user_id=_BACKEND_OWNER)) == _BACKEND_OWNER

        resolve.assert_not_called()


class TestTheCardsRecipientCanAnswerIt:
    def _delivered_like_the_poster_tick(self, backend: MagicMock, *questions: str) -> list[DeferredQuestion]:
        for number, question in enumerate(questions, start=1):
            DeferredQuestion.record(question, generation=number, card=_CARD, composed=True)
        poster = DeferredQuestionPosterScanner(backend=backend, user_id=resolve_user_id())
        with patch.object(notify_module, "messaging_from_overlay", return_value=backend):
            poster.scan()
        return list(DeferredQuestion.objects.order_by("pk"))

    def test_the_card_goes_to_the_admin_channel_and_the_global_admins_tap_and_reply_answer_it(
        self, drain: Drain, control_store: ControlStore
    ) -> None:
        backend = _backend()
        control_store.set_setting("overlays", _OVERLAY_OWNER)
        tapped, typed = self._delivered_like_the_poster_tick(
            backend, "Can I ship the widgets?", "Can I ship the gadgets?"
        )
        assert (tapped.slack_channel, typed.slack_channel) == (ADMIN_CHANNEL, ADMIN_CHANNEL)
        backend.open_dm.assert_not_called()
        [typed] = _as_posted_in_an_admin_dm(typed)
        _reply(f"#{typed.pk} 2")

        assert answer_from_click(_tap(tapped, user=_OWNER), backend=backend)
        drain(backend, _ReadsEverythingAsAnAnswer())

        assert [DeferredQuestion.objects.get(pk=row.pk).answer_text for row in (tapped, typed)] == ["Yes", "No"]

    def test_the_recipient_still_answers_when_the_backend_names_a_different_id(
        self, drain: Drain, control_store: ControlStore
    ) -> None:
        backend = _backend(user_id=_BACKEND_OWNER)
        control_store.set_setting("overlays", _OVERLAY_OWNER)
        tapped, typed, stranger = self._delivered_like_the_poster_tick(
            backend, "Can I ship the widgets?", "Can I ship the gadgets?", "Can I ship the gizmos?"
        )
        assert {row.slack_channel for row in (tapped, typed, stranger)} == {ADMIN_CHANNEL}
        backend.open_dm.assert_not_called()
        typed, stranger = _as_posted_in_an_admin_dm(typed, stranger)
        _reply(f"#{typed.pk} 2")
        _reply(f"#{stranger.pk} 1", user=_STRANGER, slack_ts="1800000009.000200")

        assert answer_from_click(_tap(tapped, user=_OWNER), backend=backend)
        assert not answer_from_click(_tap(stranger, user=_STRANGER), backend=backend)
        drain(backend, _ReadsEverythingAsAnAnswer())

        assert [DeferredQuestion.objects.get(pk=row.pk).answer_text for row in (tapped, typed)] == ["Yes", "No"]
        assert DeferredQuestion.objects.get(pk=stranger.pk).is_pending


class TestAColleagueRequestersCardIsAnAdminChannelCard:
    def _the_requesters_card(self, backend: MagicMock) -> DeferredQuestion:
        user = get_user_model().objects.create_user(username="requester")
        OperatorIdentity.objects.create(user=user, platform="github", handle="requester")
        OperatorIdentity.objects.create(user=user, platform="slack", handle=_REQUESTER)
        ticket = Ticket.objects.create(requested_by="github:requester")
        session = Session.objects.create(ticket=ticket)
        DeferredQuestion.record("Can I ship the widgets?", card=_CARD, composed=True, task_session=session)
        with patch.object(notify_module, "messaging_from_overlay", return_value=backend):
            drain_unmirrored_deferred_questions(user_id=_OWNER, backend=backend)
        return DeferredQuestion.objects.get()

    def test_it_is_posted_in_the_admin_channel_where_an_admin_answers_and_the_requester_does_not(self) -> None:
        backend = _backend(user_id=_BACKEND_OWNER)
        row = self._the_requesters_card(backend)
        backend.open_dm.assert_not_called()

        with _owner_is(_OWNER):
            assert row.slack_channel == ADMIN_CHANNEL
            assert [is_question_addressee(row, who, backend) for who in (_REQUESTER, _OWNER, _STRANGER)] == [
                False,
                True,
                False,
            ]
            assert not answer_from_click(_tap(row, user=_REQUESTER), backend=backend)
            assert not answer_from_click(_tap(row, user=_STRANGER), backend=backend)

        assert DeferredQuestion.objects.get(pk=row.pk).is_pending

    def test_an_admin_taps_it_in_the_admin_channel(self) -> None:
        backend = _backend(user_id=_BACKEND_OWNER)
        row = self._the_requesters_card(backend)

        with _owner_is(_OWNER):
            assert answer_from_click(_tap(row, user=_OWNER), backend=backend)

        assert DeferredQuestion.objects.get(pk=row.pk).answer_text == "Yes"


class TestAFailedOwnerResolution:
    def test_returns_no_owner_and_logs_a_warning_with_the_traceback(self, lines: list[logging.LogRecord]) -> None:
        with patch.object(question_answers, "resolve_user_id", side_effect=OSError("config store unreadable")):
            assert configured_owner_id(_backend()) == ""

        [line] = lines
        assert line.levelno == logging.WARNING
        assert line.exc_info is not None

    def test_a_tap_then_records_nothing(self) -> None:
        backend = _backend()
        [row] = _posted(backend, "Can I ship the widgets?")

        with patch.object(question_answers, "resolve_user_id", side_effect=OSError("config store unreadable")):
            assert not answer_from_click(_tap(row), backend=backend)

        row.refresh_from_db()
        assert row.is_pending

    def test_both_sources_empty_warn_once_per_process(self, lines: list[logging.LogRecord]) -> None:
        with _owner_is(""):
            assert [configured_owner_id(_backend()) for _ in range(3)] == ["", "", ""]

        [line] = lines
        assert line.levelno == logging.WARNING


class TestEveryDroppedTapSaysWhy:
    def _one_line(self, lines: list[logging.LogRecord], reason: str, level: int) -> str:
        [line] = _taps(lines)
        assert (line.levelno, f"tap {reason}" in line.getMessage()) == (level, True), line.getMessage()
        return line.getMessage()

    def test_a_stranger_is_named_as_not_the_owner_without_any_slack_id(self, lines: list[logging.LogRecord]) -> None:
        backend = _backend()
        [row] = _posted(backend, "Can I ship the widgets?")

        with _owner_is(_OWNER):
            assert not answer_from_click(_tap(row, user=_STRANGER), backend=backend)

        message = self._one_line(lines, "not-the-owner", logging.WARNING)
        assert "owner_configured=True" in message
        assert "tapper_is_owner=False" in message
        assert not any(raw in message for raw in (_OWNER, _STRANGER, _CHANNEL))
        assert DeferredQuestion.objects.get(pk=row.pk).is_pending

    def test_no_owner_id_is_a_warning(self, lines: list[logging.LogRecord]) -> None:
        backend = _backend()
        [row] = _posted(backend, "Can I ship the widgets?")

        with _owner_is(""):
            assert not answer_from_click(_tap(row), backend=backend)

        assert "owner_configured=False" in self._one_line(lines, "no-owner-id", logging.WARNING)

    def test_a_card_nobody_posted_is_a_warning(self, lines: list[logging.LogRecord]) -> None:
        backend = _backend()
        [row] = _posted(backend, "Can I ship the widgets?")
        payload = _tap(row)
        payload["message"] = {"ts": "1.0"}

        with _owner_is(_OWNER):
            assert not answer_from_click(payload, backend=backend)

        self._one_line(lines, "no-question", logging.WARNING)

    def test_an_option_the_card_no_longer_offers_is_a_warning(self, lines: list[logging.LogRecord]) -> None:
        backend = _backend()
        [row] = _posted(backend, "Can I ship the widgets?")
        payload = _tap(row)
        payload["actions"][0]["text"]["text"] = "Something else"

        with _owner_is(_OWNER):
            assert not answer_from_click(payload, backend=backend)

        self._one_line(lines, "option-gone", logging.WARNING)
        assert DeferredQuestion.objects.get(pk=row.pk).is_pending

    def test_a_button_of_another_message_is_only_info(self, lines: list[logging.LogRecord]) -> None:
        backend = _backend()
        [row] = _posted(backend, "Can I ship the widgets?")
        payload = _tap(row)
        payload["actions"][0]["action_id"] = "somebody-elses-button"

        with _owner_is(_OWNER):
            assert not answer_from_click(payload, backend=backend)

        self._one_line(lines, "not-an-option", logging.INFO)

    def test_a_second_tap_closes_the_card_as_already_answered_and_logs_info(
        self, lines: list[logging.LogRecord]
    ) -> None:
        backend = _backend()
        [row] = _posted(backend, "Can I ship the widgets?")
        with _owner_is(_OWNER):
            assert answer_from_click(_tap(row, index=1), backend=backend)
            lines.clear()

            assert not answer_from_click(_tap(row, index=2), backend=backend)

        assert f"question={row.pk} " in self._one_line(lines, "already-closed", logging.INFO)
        assert "Already answered: Yes" in backend.update_message.call_args.kwargs["text"]


class TestATypedReplyWhenTheBackendHoldsNoOwnerId:
    def _closed_card(self, backend: MagicMock, row: DeferredQuestion, closing: str) -> bool:
        edits = [call.kwargs for call in backend.update_message.call_args_list if call.kwargs["ts"] == row.slack_ts]
        return any(closing in edit["text"] for edit in edits)

    def test_the_owner_digit_in_a_card_thread_answers_that_question_and_closes_its_card(
        self, control_store: ControlStore
    ) -> None:
        backend, reader = _backend(), _ReadsEverythingAsAnAnswer()
        first, second = _as_posted_in_an_admin_dm(
            *_posted(backend, "Can I ship the widgets?", "Can I ship the gadgets?")
        )
        reply = _reply("1", thread_ts=first.slack_ts)

        control_store.set_setting("overlays", _OVERLAY_OWNER)
        _cycle(backend, reader)

        first.refresh_from_db()
        reply.refresh_from_db()
        assert (first.answer_text, first.resolved_via) == ("Yes", "slack")
        assert DeferredQuestion.objects.get(pk=second.pk).is_pending
        assert reply.answer_kind == PendingChatInjection.AnswerKind.QUESTION_REPLY
        assert self._closed_card(backend, first, "You chose: Yes")
        assert reader.read == []

    def test_a_top_level_owner_digit_answers_the_only_live_question(
        self, drain: Drain, control_store: ControlStore
    ) -> None:
        backend = _backend()
        [only] = _as_posted_in_an_admin_dm(*_posted(backend, "Can I ship the widgets?"))
        _reply("2")

        control_store.set_setting("overlays", _OVERLAY_OWNER)
        drain(backend, _ReadsEverythingAsAnAnswer())

        only.refresh_from_db()
        assert (only.answer_text, only.resolved_via) == ("No", "slack")
        assert self._closed_card(backend, only, "You chose: No")

    def test_an_owner_reply_naming_a_question_by_id_answers_that_one(
        self, drain: Drain, control_store: ControlStore
    ) -> None:
        backend = _backend()
        first, second = _as_posted_in_an_admin_dm(
            *_posted(backend, "Can I ship the widgets?", "Can I ship the gadgets?")
        )
        _reply(f"#{second.pk} 1")

        control_store.set_setting("overlays", _OVERLAY_OWNER)
        drain(backend, _ReadsEverythingAsAnAnswer())

        assert DeferredQuestion.objects.get(pk=second.pk).answer_text == "Yes"
        assert DeferredQuestion.objects.get(pk=first.pk).is_pending

    def test_an_owner_typed_word_naming_an_option_answers_and_closes_the_card(
        self, drain: Drain, control_store: ControlStore
    ) -> None:
        backend, reader = _backend(), _ReadsEverythingAsAnAnswer()
        [only] = _as_posted_in_an_admin_dm(*_posted(backend, "Can I ship the widgets?"))
        _reply("yes")

        control_store.set_setting("overlays", _OVERLAY_OWNER)

        with patch.object(one_shot, "run_one_shot_strict", return_value='{"option": 0}') as option_turn:
            drain(backend, reader)

        only.refresh_from_db()
        assert (only.answer_text, only.resolved_via) == ("Yes", "slack")
        assert self._closed_card(backend, only, "You chose: Yes")
        assert reader.read == ["yes"]
        option_turn.assert_not_called()

    def test_a_top_level_owner_digit_answers_nothing_while_two_questions_are_live(
        self, drain: Drain, control_store: ControlStore
    ) -> None:
        backend = _backend()
        rows = _as_posted_in_an_admin_dm(*_posted(backend, "Can I ship the widgets?", "Can I ship the gadgets?"))
        reply = _reply("1")

        control_store.set_setting("overlays", _OVERLAY_OWNER)
        drain(backend, _ReadsEverythingAsAnAnswer())

        reply.refresh_from_db()
        assert all(DeferredQuestion.objects.get(pk=row.pk).is_pending for row in rows)
        assert reply.answer_kind != PendingChatInjection.AnswerKind.QUESTION_REPLY

    def test_another_users_thread_reply_answers_nothing(self, control_store: ControlStore) -> None:
        backend = _backend()
        [row] = _as_posted_in_an_admin_dm(*_posted(backend, "Can I ship the widgets?"))
        _reply("1", user=_STRANGER, thread_ts=row.slack_ts)

        control_store.set_setting("overlays", _OVERLAY_OWNER)
        _cycle(backend, _ReadsEverythingAsAnAnswer())

        assert DeferredQuestion.objects.get(pk=row.pk).is_pending
        backend.update_message.assert_not_called()

    def test_the_owner_reply_answers_nothing_once_no_owner_id_resolves(self, drain: Drain) -> None:
        backend = _backend()
        [row] = _as_posted_in_an_admin_dm(*_posted(backend, "Can I ship the widgets?"))
        _reply("1")

        with _owner_is(""):
            drain(backend, _ReadsEverythingAsAnAnswer())

        assert DeferredQuestion.objects.get(pk=row.pk).is_pending
        backend.update_message.assert_not_called()


class TestAcceptedOwnerIds:
    def test_the_configured_id_and_the_one_cards_are_delivered_to_are_both_accepted(self) -> None:
        with patch("teatree.owner_asks.question_answers.resolve_user_id", return_value="UDELIVERY"):
            assert accepted_owner_ids("UCONFIG") == {"UCONFIG", "UDELIVERY"}

    def test_nothing_is_accepted_when_no_id_resolves(self) -> None:
        with patch("teatree.owner_asks.question_answers.resolve_user_id", return_value=""):
            assert accepted_owner_ids("") == set()
