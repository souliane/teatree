import datetime as dt
import functools
import json
import logging
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from unittest.mock import MagicMock, patch

import pytest
from django.contrib.auth import get_user_model

from teatree.agents import one_shot
from teatree.agents.one_shot import OneShotSpec
from teatree.core.factory.report import UnreportedError
from teatree.core.modelkit.card_subject import CardSubject
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import CardOption, QuestionCard
from teatree.core.models import (
    BotPing,
    DeferredQuestion,
    DmContext,
    OperatorIdentity,
    PendingChatInjection,
    Session,
    Task,
    ThreadBinding,
    Ticket,
    TicketDmPost,
    TicketDmThread,
)
from teatree.core.models.plan_artifact import PlanArtifact
from teatree.core.models.question_text import question_fingerprint
from teatree.core.models.task_handoff import CARD_DISCUSSION_PREFIX, dispatch_reason
from teatree.core.models.types import AdequacySection, PlanAdequacy
from teatree.core.notify_question_drains import reask_escalated_questions
from teatree.llm.credentials import CredentialError
from teatree.loop.inbound_reading import read_inbound
from teatree.loop.question_binding import BoundAnswer, bind_reply
from teatree.loop.scanners.askuserquestion_reply import AskUserQuestionReplyScanner
from teatree.loop.slack_answer import cycle
from teatree.loop.slack_answer.cycle import run_slack_answer_cycle
from teatree.owner_asks import option_reading
from teatree.started_tickets.asks import AskKind, record_ask
from teatree.types import card_marker

pytestmark = pytest.mark.django_db

_OWNER = "U0DEMOOWNER"
_CHANNEL = "D0DEMOOWNER"
_CARD_TS = "1800000000.000100"
_LOGGER = "teatree.owner_asks.option_reading"
_APPROVAL = (
    CardOption("Approve once", "I skip the browser test this time.", recommended=True),
    CardOption("Not now", "I run the browser test first."),
)
_REMOVAL = (
    CardOption("Keep them", "I leave the copies where they are.", recommended=True),
    CardOption("Remove them", "I delete the copies."),
)
_REMOVAL_CHOICES = (
    CardOption("Remove them", "I delete every copy.", recommended=True),
    CardOption("Remove only the old ones", "I delete the copies older than a week."),
    CardOption("Keep them", "I leave the copies where they are."),
)
_SKIP_QUESTION = "May I skip the browser test once for this change?"
_REMOVE_QUESTION = "Do you want the leftover copies removed?"
_OPTIONS = {_SKIP_QUESTION: _APPROVAL, _REMOVE_QUESTION: _REMOVAL}
_ADEQUACY = PlanAdequacy(
    design=AdequacySection(content="the fixture ticket's plan"),
    integration_seams=AdequacySection(none_reason="a fixture ticket touches no seam"),
    edge_cases=AdequacySection(none_reason="a fixture ticket has no edge cases"),
    test_strategy=AdequacySection(content="the test that builds this fixture"),
    acceptance_criteria=AdequacySection(none_reason="the fixture declares no acceptance criteria"),
)


class _Collect(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


@pytest.fixture
def lines() -> Iterator[list[logging.LogRecord]]:
    """Everything the module logs, collected on its own logger so core's lazy log setup cannot drop a line."""
    logger, handler, level = logging.getLogger(_LOGGER), _Collect(), logging.getLogger(_LOGGER).level
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    yield handler.records
    logger.removeHandler(handler)
    logger.setLevel(level)


class _Clock:
    now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    """A fresh cooldown on a clock the test steers, so one test's failed turn never holds back the next."""
    steered = _Clock()
    cooldown = option_reading.TurnCooldown(option_reading.TURN_COOLDOWN_SECONDS, clock=steered)
    monkeypatch.setattr(option_reading, "turn_cooldown", cooldown)
    return steered


class _Model:
    def __init__(self, *replies: str | Exception | None) -> None:
        self.replies = list(replies)
        self.prompts: list[str] = []
        self.specs: list[OneShotSpec] = []

    def __call__(self, prompt: str, spec: OneShotSpec) -> str | None:
        self.prompts.append(prompt)
        self.specs.append(spec)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def _model(*replies: str | Exception | None) -> tuple[_Model, AbstractContextManager[object]]:
    fake = _Model(*replies)
    return fake, patch.object(one_shot, "run_one_shot_strict", fake)


def _backend() -> MagicMock:
    backend = MagicMock()
    backend.user_id = _OWNER
    backend.update_message.return_value = {"ok": True}
    backend.react.return_value = {"ok": True}
    backend.react_routed.return_value = {"ok": True}
    backend.configure_mock(**{"route_token": "self", "_is_self_dm.return_value": True})
    backend.get_permalink.return_value = "https://acme.slack.example/archives/D0DEMOOWNER/p1800000000000100"
    backend.post_message.return_value = {"ok": True, "ts": "1800000100.000100"}
    return backend


def _card(question: str, *options: CardOption, slack_ts: str = _CARD_TS, **fields: object) -> DeferredQuestion:
    card = QuestionCard(
        decision=AdminDecision.PUBLIC_POST,
        checked=("No standing answer covers it.",),
        blocker="Only the owner can choose.",
        why="The answer changes what the factory does next.",
        options=options,
        about=CardSubject.factory("The browser test of this change"),
    )
    return DeferredQuestion.record(
        question, card=card, slack_channel=_CHANNEL, slack_ts=slack_ts, composed=True, **fields
    )


def _live(row: DeferredQuestion) -> list[dict]:
    return json.loads(row.options_json)


def _reply(text: str, *, thread_ts: str = "", slack_ts: str = "1800000009.000100") -> PendingChatInjection:
    row = PendingChatInjection.record(
        channel=_CHANNEL, slack_ts=slack_ts, text=text, context=DmContext(user_id=_OWNER, thread_ts=thread_ts)
    )
    assert row is not None
    return row


def _parked_ticket() -> Task:
    ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR, state=Ticket.State.WORK_STARTED)
    PlanArtifact.record(ticket=ticket, plan_text="plan", recorded_by="tests", base_sha="c" * 40, adequacy=_ADEQUACY)
    session = Session.objects.create(ticket=ticket, agent_id="coding")
    return Task.objects.create(ticket=ticket, session=session, phase="coding", status=Task.Status.COMPLETED)


def _later(*, days: int) -> dt.datetime:
    return dt.datetime.fromtimestamp(float(_CARD_TS), tz=dt.UTC) + dt.timedelta(days=days)


_READER = functools.partial(read_inbound, one_shot=lambda *_args, **_kwargs: None)

type Drain = Callable[[MagicMock], None]


def _scanner(backend: MagicMock) -> None:
    AskUserQuestionReplyScanner(backend=backend, reader=_READER).scan()


def _cycle(backend: MagicMock) -> None:
    run_slack_answer_cycle(messaging_resolver=lambda _overlay: backend, reader=_READER)


@pytest.fixture(params=[_scanner, _cycle], ids=["scanner", "cycle"])
def drain(request: pytest.FixtureRequest) -> Drain:
    """The two live consumers of a typed reply: the tick-cadence scanner and the event-driven answer cycle."""
    return request.param


def _answered(question: DeferredQuestion) -> str | None:
    question.refresh_from_db()
    return question.answer_text if question.answered_at else None


def _warnings(lines: list[logging.LogRecord]) -> list[str]:
    return [line.getMessage() for line in lines if line.levelno == logging.WARNING]


def _reactions(backend: MagicMock) -> list[str]:
    calls = [*backend.react.call_args_list, *backend.react_routed.call_args_list]
    return [call.kwargs["emoji"] for call in calls]


class TestATypedWordAnswersWithTheOptionItMeans:
    @pytest.mark.parametrize(
        ("question", "typed", "model_says", "chosen"),
        [
            (_SKIP_QUESTION, "skip", '{"option": 1}', "Approve once"),
            (_REMOVE_QUESTION, "yes", '{"option": 2}', "Remove them"),
            (_REMOVE_QUESTION, "don't remove", 'Sure: {"option": 1}.', "Keep them"),
            (_SKIP_QUESTION, "now", '{"option": 2}', "Not now"),
            (_REMOVE_QUESTION, "remove some", '{"option": 1}', "Keep them"),
        ],
        ids=["skip", "yes", "negated-label-word", "partial-label-word", "label-word-then-more"],
    )
    def test_the_model_reads_which_option_the_reply_means(
        self, drain: Drain, question: str, typed: str, model_says: str, chosen: str
    ) -> None:
        row = _card(question, *_OPTIONS[question])
        _reply(typed)
        backend = _backend()
        fake, model = _model(model_says)

        with model:
            drain(backend)

        assert _answered(row) == chosen
        assert row.resolved_via == DeferredQuestion.ResolvedVia.SLACK
        assert len(fake.prompts) == 1
        recommended = _OPTIONS[question][0]
        assert f"1. {recommended.label} - {recommended.description} (recommended)" in fake.prompts[0]
        assert fake.prompts[0].count("(recommended)") == 1
        assert "leaves the choice to the factory" in fake.specs[0].system_prompt
        assert "(recommended)" in fake.specs[0].system_prompt
        assert f"You chose: {chosen} - " in backend.update_message.call_args.kwargs["text"]

    def test_the_answer_ends_the_wait_without_filing_a_ticket(self, drain: Drain) -> None:
        parked = _parked_ticket()
        row = _card(_SKIP_QUESTION, *_APPROVAL, parked_task=parked)
        reply = _reply("skip")
        backend = _backend()
        later = {"user_id": _OWNER, "backend": backend, "now": _later(days=3)}
        assert reask_escalated_questions(**later)[1] == 1
        _fake, model = _model('{"option": 1}')

        with model:
            drain(backend)

        reply.refresh_from_db()
        assert _answered(row) == "Approve once"
        assert reply.answer_kind == PendingChatInjection.AnswerKind.QUESTION_REPLY
        assert Ticket.objects.count() == 1
        assert Task.objects.filter(ticket=parked.ticket).count() == 2
        assert reask_escalated_questions(**later) == (0, 0)

    @pytest.mark.parametrize(
        ("typed", "chosen"), [("remove", "Remove them"), ("KEEP", "Keep them"), ("remove them!", "Remove them")]
    )
    def test_a_word_naming_one_option_takes_it_without_a_model_turn(
        self, drain: Drain, typed: str, chosen: str, lines: list[logging.LogRecord]
    ) -> None:
        row = _card(_REMOVE_QUESTION, *_REMOVAL)
        _reply(typed)
        fake, model = _model()

        with model:
            drain(_backend())

        assert _answered(row) == chosen
        assert fake.prompts == []
        assert [line.getMessage() for line in lines] == [f"question {row.pk}: the reply names option {chosen!r}"]

    def test_a_reply_leaving_the_choice_to_the_factory_is_read_as_the_recommended_option(self, drain: Drain) -> None:
        row = _card(_SKIP_QUESTION, *_APPROVAL)
        _reply("you pick")
        fake, model = _model('{"option": 2}')

        with model:
            drain(_backend())

        assert _answered(row) == "Approve once"
        assert fake.prompts == []

    def test_a_word_leading_two_options_goes_to_the_model(self, drain: Drain) -> None:
        row = _card(_REMOVE_QUESTION, *_REMOVAL_CHOICES)
        _reply("remove")
        fake, model = _model('{"option": 2}')

        with model:
            drain(_backend())

        assert _answered(row) == "Remove only the old ones"
        assert len(fake.prompts) == 1

    def test_a_coalesced_unit_goes_to_the_model_as_one_text(self) -> None:
        row = _card(_SKIP_QUESTION, *_APPROVAL)
        _reply("skip", slack_ts="1800000009.000100")
        _reply("I said skip!", slack_ts="1800000009.000200")
        fake, model = _model('{"option": 1}')

        with model:
            _cycle(_backend())

        assert _answered(row) == "Approve once\nskip\nI said skip!"
        assert "skip\nI said skip!" in fake.prompts[0]

    def test_the_owners_reply_is_read_on_the_balanced_tier(self) -> None:
        row = _card(_SKIP_QUESTION, *_APPROVAL)
        fake, model = _model('{"option": 0}')

        with model:
            option_reading.answer_in_words("please " * 3, row, reader=_READER, live_options=_live(row))

        assert [spec.tier for spec in fake.specs] == ["balanced"]

    def test_the_turn_is_bounded_in_time_and_in_the_reply_it_carries(self) -> None:
        row = _card(_SKIP_QUESTION, *_APPROVAL)
        fake, model = _model('{"option": 0}')

        with model:
            option_reading.answer_in_words("please " * 2000, row, reader=_READER, live_options=_live(row))

        assert fake.specs[0].timeout_seconds == pytest.approx(30.0)
        assert len(fake.prompts[0].rsplit("Reply: ", 1)[-1]) == 4000

    def test_a_consumer_bounds_the_turn_in_time_and_in_the_reply_it_carries(self, drain: Drain) -> None:
        row = _card(_SKIP_QUESTION, *_APPROVAL)
        _reply("please " * 2000)
        fake, model = _model('{"option": 0}')

        with model:
            drain(_backend())

        assert fake.specs[0].timeout_seconds == pytest.approx(30.0)
        assert len(fake.prompts[0].rsplit("Reply: ", 1)[-1]) == 4000
        assert _answered(row) is None

    def test_an_addressed_reply_maps_the_same_way(self, drain: Drain) -> None:
        row = _card(_SKIP_QUESTION, *_APPROVAL)
        _reply(f"#{row.pk} skip", thread_ts="")
        fake, model = _model('{"option": 1}')

        with model:
            drain(_backend())

        assert _answered(row) == "Approve once"
        assert "#" not in fake.prompts[0].rsplit("\n", 1)[-1]


class TestALongerReplyKeepsTheOwnersWords:
    _CONDITION = "yes, but only with a test record"

    def test_the_answer_is_the_label_then_the_words(self, drain: Drain) -> None:
        row = _card(_SKIP_QUESTION, *_APPROVAL)
        _reply(self._CONDITION)
        _fake, model = _model('{"option": 1}')

        with model:
            drain(_backend())

        assert _answered(row) == f"Approve once\n{self._CONDITION}"

    def test_the_resumed_task_is_told_the_condition(self, drain: Drain) -> None:
        parked = _parked_ticket()
        row = _card(_SKIP_QUESTION, *_APPROVAL, parked_task=parked)
        _reply(self._CONDITION)
        _fake, model = _model('{"option": 1}')

        with model:
            drain(_backend())

        resumed = Task.objects.filter(ticket=parked.ticket).exclude(pk=parked.pk).get()
        assert _answered(row) is not None
        assert "test record" in dispatch_reason(resumed)

    def test_the_step_an_agent_card_no_task_waits_on_is_told_the_condition(self, drain: Drain) -> None:
        parked = _parked_ticket()
        row = _card(
            _SKIP_QUESTION,
            *_APPROVAL,
            task_session=parked.session,
            dedupe_marker=card_marker(AdminDecision.ARCHITECTURE, question_fingerprint(_SKIP_QUESTION)),
        )
        _reply(self._CONDITION)
        _fake, model = _model('{"option": 1}')

        with model:
            drain(_backend())

        step = Task.objects.filter(ticket=parked.ticket).exclude(pk=parked.pk).get()
        assert _answered(row) is not None
        assert "test record" in dispatch_reason(step)

    def test_a_reply_equal_to_a_long_label_stays_the_bare_label(self, drain: Drain) -> None:
        row = _card(_REMOVE_QUESTION, *_REMOVAL_CHOICES)
        _reply("remove only the old ones")
        _fake, model = _model()

        with model:
            drain(_backend())

        assert _answered(row) == "Remove only the old ones"


class TestAReplyThatPicksNoOption:
    def test_it_leaves_the_question_pending_and_says_why_once(
        self, drain: Drain, lines: list[logging.LogRecord]
    ) -> None:
        row = _card(_SKIP_QUESTION, *_APPROVAL)
        _reply("banana")
        _fake, model = _model('{"option": 0}')

        with model:
            drain(_backend())

        assert _answered(row) is None
        assert _warnings(lines) == [f"question {row.pk}: the reply picks none of its 2 options, so it stays pending"]
        logged = " ".join(line.getMessage() for line in lines)
        assert not {"banana", _OWNER, _CHANNEL} & set(logged.split())

    def test_it_is_then_handled_as_any_unbound_message_on_its_own_task(self) -> None:
        row = _card(_SKIP_QUESTION, *_APPROVAL)
        reply = _reply("banana")
        _fake, model = _model('{"option": 0}')

        with model:
            _cycle(_backend())

        reply.refresh_from_db()
        assert _answered(row) is None
        assert reply.answer_kind == PendingChatInjection.AnswerKind.DELEGATED
        assert Ticket.objects.filter(issue_url__contains=reply.slack_ts).count() == 0
        assert Task.objects.filter(slack_origin__slack_ts=reply.slack_ts).count() == 1

    @pytest.mark.parametrize(
        "typed",
        [
            "I am not sure, please ask the coordinator",
            "banana split sundae again",
            "ask me again after the release goes out",
        ],
        ids=["a-plea-for-help", "nonsense", "a-later-time"],
    )
    def test_a_reply_naming_no_option_is_not_an_answer_whatever_its_length(self, drain: Drain, typed: str) -> None:
        row = _card(_SKIP_QUESTION, *_APPROVAL)
        _reply(typed)
        backend = _backend()
        fake, model = _model('{"option": 0}')

        with model:
            drain(backend)

        assert _answered(row) is None
        assert len(fake.prompts) == 1
        assert "white_check_mark" not in _reactions(backend)


class TestAReplyInTheCardThreadThatNamesNoOption:
    @pytest.mark.parametrize(
        "typed",
        [
            "ask coordinator for help, I am not sure",
            "what is this about?",
            "which MR????",
            "banana split sundae again",
            "ask me again after the release goes out",
        ],
        ids=["a-plea-for-help", "a-question", "a-question-in-capitals", "nonsense", "a-later-time"],
    )
    def test_the_card_stays_pending_and_its_task_is_asked_to_discuss_it(self, typed: str) -> None:
        parked = _parked_ticket()
        row = _card(_SKIP_QUESTION, *_APPROVAL, parked_task=parked)
        reply = _reply(typed, thread_ts=_CARD_TS)
        backend = _backend()
        _fake, model = _model('{"option": 0}')

        with model:
            _cycle(backend)

        reply.refresh_from_db()
        discussion = parked.child_tasks.get()
        assert _answered(row) is None
        assert _reactions(backend) == ["eyes"]
        assert reply.answer_kind == PendingChatInjection.AnswerKind.DELEGATED
        assert discussion.execution_reason.startswith(CARD_DISCUSSION_PREFIX)
        assert typed in discussion.execution_reason
        assert reask_escalated_questions(user_id=_OWNER, backend=backend, now=_later(days=3)) == (1, 1)


class TestAFailedReadingWaitsForTheNextTick:
    @pytest.mark.parametrize(
        ("model_says", "reason"),
        [
            (RuntimeError("no harness"), "the turn raised"),
            (None, "the turn returned nothing"),
            ("the first one", "the answer was unusable"),
            ('{"option": 3}', "the answer was unusable"),
            ('{"option": 7}', "the answer was unusable"),
            ('{"option": true}', "the answer was unusable"),
            ('{"option": "1"}', "the answer was unusable"),
        ],
        ids=["raises", "nothing", "prose", "one-past-the-end", "out-of-range", "bool", "string"],
    )
    def test_the_reply_is_neither_answered_as_typed_nor_filed_and_the_failure_named(
        self, drain: Drain, model_says: str | Exception | None, reason: str, lines: list[logging.LogRecord]
    ) -> None:
        row = _card(_SKIP_QUESTION, *_APPROVAL)
        reply = _reply("skip")
        tickets, tasks = Ticket.objects.count(), Task.objects.count()
        _fake, model = _model(model_says)

        with model:
            drain(_backend())

        reply.refresh_from_db()
        assert _answered(row) is None
        assert reply.loop_replied_at is None
        assert (Ticket.objects.count(), Task.objects.count()) == (tickets, tasks)
        assert _warnings(lines) == [f"question {row.pk}: the option reading failed: {reason}"]

    def test_the_next_tick_reads_the_same_reply_and_answers_it(self, drain: Drain, clock: _Clock) -> None:
        row = _card(_SKIP_QUESTION, *_APPROVAL)
        _reply("skip")
        _failed, down = _model(None)
        _fake, up = _model('{"option": 1}')
        with down:
            drain(_backend())
        assert _answered(row) is None

        clock.now += option_reading.TURN_COOLDOWN_SECONDS
        with up:
            drain(_backend())

        assert _answered(row) == "Approve once"

    def test_a_test_that_fakes_no_model_gets_the_failure_path_not_a_live_turn(
        self, drain: Drain, lines: list[logging.LogRecord]
    ) -> None:
        row = _card(_SKIP_QUESTION, *_APPROVAL)
        _reply("skip")

        drain(_backend())

        assert _answered(row) is None
        assert _warnings(lines) == [f"question {row.pk}: the option reading failed: the turn raised"]

    def test_a_refused_credential_is_not_a_failed_reading(self) -> None:
        row = _card(_SKIP_QUESTION, *_APPROVAL)
        _fake, model = _model(CredentialError("refused"))

        with model, pytest.raises(CredentialError):
            option_reading.answer_in_words("skip", row, reader=_READER, live_options=_live(row))

    def test_a_consumer_leaves_the_reply_for_the_next_tick_and_logs_the_refusal(
        self, drain: Drain, caplog: pytest.LogCaptureFixture
    ) -> None:
        row = _card(_SKIP_QUESTION, *_APPROVAL)
        reply = _reply("skip")
        tickets, tasks = Ticket.objects.count(), Task.objects.count()
        _refused, down = _model(CredentialError("no token to read the reply with"))
        _fake, up = _model('{"option": 1}')

        with caplog.at_level(logging.WARNING), down:
            drain(_backend())

        reply.refresh_from_db()
        assert _answered(row) is None
        assert reply.loop_replied_at is None
        assert (Ticket.objects.count(), Task.objects.count()) == (tickets, tasks)
        assert option_reading.turn_cooldown.remaining() == 0
        failures = [(record.getMessage(), record.exc_info and record.exc_info[1]) for record in caplog.records]
        assert any("no token to read the reply with" in f"{message} {error}" for message, error in failures)

        with up:
            drain(_backend())

        assert _answered(row) == "Approve once"


class TestAFailedTurnHoldsTheNextOneOff:
    def test_no_turn_is_spawned_until_the_cooldown_ends(self, drain: Drain, clock: _Clock) -> None:
        row = _card(_SKIP_QUESTION, *_APPROVAL)
        _reply("skip")
        fake, model = _model(None, '{"option": 1}')

        with model:
            drain(_backend())
            clock.now += 59
            drain(_backend())
            assert len(fake.prompts) == 1
            assert _answered(row) is None
            clock.now += 1
            drain(_backend())

        assert len(fake.prompts) == 2
        assert _answered(row) == "Approve once"


class TestAReplyIsNeverBoundToOptionsTheHashDoesNotVouchFor:
    """A digit is checked against ``options_hash`` before it maps to a label; a typed word is held to the same check."""

    _HASH_THE_PRODUCER_KEEPS = "directive_ratify:7:1"
    _OWNERS_PICK = (
        CardOption("send back", "I send the work back with your note.", recommended=True),
        CardOption("investigate", "I look into why it halted."),
        CardOption("ignore", "I drop the ticket."),
    )
    _NAMING_ONE = "its options_hash does not vouch for its options, so a reply naming one is applied as typed"
    _NAMING_NONE = "its options_hash does not vouch for its options and the reply names none, so it stays pending"

    @staticmethod
    def _typed(drain: Drain, typed: str) -> tuple[MagicMock, _Model]:
        _reply(typed)
        backend = _backend()
        fake, model = _model('{"option": 1}')

        with model:
            drain(backend)

        return backend, fake

    def test_a_producer_keeping_its_own_key_gets_a_reply_naming_an_option_as_typed(
        self, drain: Drain, lines: list[logging.LogRecord]
    ) -> None:
        row = _card(_SKIP_QUESTION, *_APPROVAL, options_hash=self._HASH_THE_PRODUCER_KEEPS)

        backend, fake = self._typed(drain, "approve")

        assert fake.prompts == []
        assert _answered(row) == "approve"
        assert "You answered: approve" in backend.update_message.call_args.kwargs["text"]
        assert [line.getMessage() for line in lines] == [f"question {row.pk}: {self._NAMING_ONE}"]

    def test_a_producer_keeping_its_own_key_gets_a_reply_led_by_a_label_as_typed(self, drain: Drain) -> None:
        row = _card(_SKIP_QUESTION, *self._OWNERS_PICK, options_hash=self._HASH_THE_PRODUCER_KEEPS)

        _, fake = self._typed(drain, "send back: use the other API")

        assert fake.prompts == []
        assert _answered(row) == "send back: use the other API"

    @pytest.mark.parametrize(
        ("options", "typed"),
        [
            (_APPROVAL, "skip"),
            (_APPROVAL, "approve later"),
            (_OWNERS_PICK, "I am not sure, please ask the coordinator"),
            (_APPROVAL, "approve once the tests pass"),
        ],
        ids=[
            "a-word-no-label-starts-with",
            "half-a-label-then-more",
            "a-sentence-no-label-leads",
            "a-sentence-a-whole-label-leads-without-a-colon",
        ],
    )
    def test_a_producer_keeping_its_own_key_leaves_a_reply_naming_none_pending(
        self, drain: Drain, lines: list[logging.LogRecord], options: tuple[CardOption, ...], typed: str
    ) -> None:
        row = _card(_SKIP_QUESTION, *options, options_hash=self._HASH_THE_PRODUCER_KEEPS)

        _, fake = self._typed(drain, typed)

        assert fake.prompts == []
        assert _answered(row) is None
        assert _warnings(lines) == [f"question {row.pk}: {self._NAMING_NONE}"]

    def test_options_rewritten_after_the_card_was_sent_still_take_their_exact_label(
        self, drain: Drain, lines: list[logging.LogRecord]
    ) -> None:
        row = _card(_SKIP_QUESTION, *_APPROVAL)
        rewritten = [{"label": "Skip", "description": "Changed after the card went out."}]
        DeferredQuestion.objects.filter(pk=row.pk).update(options_json=json.dumps(rewritten))
        row.refresh_from_db()

        _, fake = self._typed(drain, "skip")

        assert fake.prompts == []
        assert _answered(row) == "skip"
        assert [line.getMessage() for line in lines] == [f"question {row.pk}: {self._NAMING_ONE}"]

    def test_a_card_whose_hash_still_matches_is_read_as_before(self, drain: Drain) -> None:
        row = _card(_SKIP_QUESTION, *_APPROVAL)
        _reply("skip")
        fake, model = _model('{"option": 1}')

        with model:
            drain(_backend())

        assert _answered(row) == "Approve once"
        assert len(fake.prompts) == 1


class TestAStartedTicketAskNeverReadsAModelForFreeText:
    def test_a_reply_that_names_no_option_is_no_answer_and_takes_no_model_turn(self, drain: Drain) -> None:
        ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR, state=Ticket.State.WORK_STARTED)
        ask = record_ask(ticket, AskKind.HALT, anchor_pk=0, problem="The review failed", now=_later(days=0))
        DeferredQuestion.objects.filter(pk=ask.pk).update(slack_channel=_CHANNEL, slack_ts=_CARD_TS)
        _reply("try a smaller diff")
        fake, model = _model('{"option": 0}')

        with model:
            drain(_backend())

        assert fake.prompts == []
        assert _answered(ask) is None


class TestWhatTheOldBinderAlreadyDid:
    def test_a_digit_maps_by_position_without_a_model_turn(self, drain: Drain) -> None:
        row = _card(_SKIP_QUESTION, *_APPROVAL)
        _reply("2")
        fake, model = _model()

        with model:
            drain(_backend())

        assert _answered(row) == "Not now"
        assert fake.prompts == []

    def test_a_reply_read_as_a_question_binds_nothing_and_says_so(
        self, drain: Drain, lines: list[logging.LogRecord]
    ) -> None:
        row = _card(_SKIP_QUESTION, *_APPROVAL)
        _reply("should I skip it?")
        fake, model = _model()

        with model:
            drain(_backend())

        assert _answered(row) is None
        assert fake.prompts == []
        assert [line.getMessage() for line in lines] == [
            f"question {row.pk}: the reply reads as a question, so it binds nothing"
        ]

    def test_a_question_without_options_takes_a_plain_word_as_typed(self, drain: Drain) -> None:
        row = DeferredQuestion.record("Ship it?", slack_channel=_CHANNEL, slack_ts=_CARD_TS)
        _reply("skip")
        fake, model = _model()

        with model:
            drain(_backend())

        assert _answered(row) == "skip"
        assert fake.prompts == []


class TestAThreadReplyThatPicksNoOptionIsADiscussion:
    """A complaint typed in the thread of a started ticket's card is not stored as the card's answer."""

    @staticmethod
    def _started_ticket_card() -> DeferredQuestion:
        ticket = Ticket.objects.create(
            role=Ticket.Role.AUTHOR,
            state=Ticket.State.WORK_STARTED,
            overlay="t3-teatree",
            issue_url="https://gitlab.com/example-group/tooling/example-factory/-/work_items/381",
            short_description="The widget rollout plan",
        )
        row = record_ask(
            ticket, AskKind.HALT, anchor_pk=0, problem="the review found a real defect", now=_later(days=0)
        )
        assert row.mark_mirrored(channel=_CHANNEL, slack_ts=_CARD_TS)
        return row

    def test_it_leaves_the_card_pending_and_starts_one_coordinator_task(self) -> None:
        row = self._started_ticket_card()
        reply = _reply("please read my earlier answer first", thread_ts=_CARD_TS)
        backend = _backend()
        _fake, model = _model('{"option": 0}')

        with model:
            _cycle(backend)

        reply.refresh_from_db()
        assert _answered(row) is None
        assert reply.answer_kind == PendingChatInjection.AnswerKind.DELEGATED
        assert Task.objects.filter(phase="coordinating", slack_origin__slack_ts=_CARD_TS).count() == 1
        assert "white_check_mark" not in [call.kwargs["emoji"] for call in backend.react.call_args_list]

    @pytest.mark.parametrize("thread_ts", [_CARD_TS, ""], ids=["in-the-thread", "top-level"])
    def test_a_bare_question_mark_is_no_answer_and_starts_one_coordinator(self, thread_ts: str) -> None:
        row = self._started_ticket_card()
        reply = _reply("?", thread_ts=thread_ts)
        backend = _backend()
        _fake, model = _model('{"option": null}')

        with model:
            _cycle(backend)

        reply.refresh_from_db()
        assert _answered(row) is None
        assert Task.objects.filter(phase="coordinating").count() == 1
        assert "white_check_mark" not in [call.kwargs["emoji"] for call in backend.react.call_args_list]

    def test_a_top_level_reply_that_picks_no_option_is_no_answer_either(self) -> None:
        row = self._started_ticket_card()
        reply = _reply("please read my earlier answer first")
        backend = _backend()
        _fake, model = _model('{"option": null}')

        with model:
            _cycle(backend)

        reply.refresh_from_db()
        assert _answered(row) is None
        assert reply.answer_kind == PendingChatInjection.AnswerKind.DELEGATED
        assert Task.objects.filter(phase="coordinating", slack_origin__slack_ts=reply.slack_ts).count() == 1
        assert "white_check_mark" not in [call.kwargs["emoji"] for call in backend.react.call_args_list]

    @pytest.mark.parametrize("typed", ["investigate", " INVESTIGATE "])
    def test_an_option_word_in_the_same_thread_still_answers_the_card(self, typed: str) -> None:
        row = self._started_ticket_card()
        _reply(typed, thread_ts=_CARD_TS)
        _fake, model = _model()

        with model:
            _cycle(_backend())

        assert _answered(row) == "investigate"
        assert not Task.objects.filter(phase="coordinating").exists()

    @pytest.mark.parametrize(
        ("typed", "stored"),
        [
            (
                "try again: split the migration out first",
                "try again, building on what exists\nsplit the migration out first",
            ),
            (
                "  Try again: split the migration out first",
                "try again, building on what exists\nsplit the migration out first",
            ),
            ("ignore: not ours", "ignore\nnot ours"),
        ],
    )
    def test_an_option_label_followed_by_a_colon_answers_the_card_as_its_label_and_the_words(
        self, typed: str, stored: str
    ) -> None:
        row = self._started_ticket_card()
        _reply(typed, thread_ts=_CARD_TS)
        _fake, model = _model('{"option": 0}')

        with model:
            _cycle(_backend())

        assert _answered(row) == stored
        assert not Task.objects.filter(phase="coordinating").exists()

    def test_the_same_shape_on_a_card_whose_options_the_model_reads_answers_it_as_its_label_and_the_words(
        self,
    ) -> None:
        row = _card(_REMOVE_QUESTION, *_REMOVAL)
        _reply("Keep them: the copies are still in use", thread_ts=_CARD_TS)
        _fake, model = _model('{"option": 0}')

        with model:
            _cycle(_backend())

        assert _answered(row) == "Keep them\nthe copies are still in use"
        assert row in DeferredQuestion.answered_by_admin(["Keep them"])
        assert not Task.objects.filter(phase="coordinating").exists()

    @pytest.mark.parametrize(
        "typed", ["do not investigate: it is the same halt", "trying again: split the migration out"]
    )
    def test_a_sentence_that_only_starts_like_an_option_is_left_to_the_coordinator(self, typed: str) -> None:
        row = self._started_ticket_card()
        _reply(typed, thread_ts=_CARD_TS)
        _fake, model = _model('{"option": 0}')

        with model:
            _cycle(_backend())

        assert _answered(row) is None
        assert Task.objects.filter(phase="coordinating", slack_origin__slack_ts=_CARD_TS).count() == 1

    def test_a_sentence_that_merely_names_an_option_is_left_to_the_coordinator(self) -> None:
        row = self._started_ticket_card()
        _reply("investigate it, the same halt came back", thread_ts=_CARD_TS)
        _fake, model = _model('{"option": 0}')

        with model:
            _cycle(_backend())

        assert _answered(row) is None
        assert Task.objects.filter(phase="coordinating", slack_origin__slack_ts=_CARD_TS).count() == 1


_NOTIFICATION_TS = "1800000005.000100"
_THREAD_ROOT = "1800000000.000010"


class TestAReplyInACardsThreadAnswersThatCard:
    def test_a_parked_tasks_bound_thread_with_no_live_session_answers_the_card(self) -> None:
        parked = _parked_ticket()
        row = _card(_SKIP_QUESTION, *_APPROVAL, parked_task=parked)
        ThreadBinding.bind(ticket=parked.ticket, channel=_CHANNEL, thread_ts=_CARD_TS)
        _reply("skip", thread_ts=_CARD_TS)
        _fake, model = _model('{"option": 1}')

        with model:
            _cycle(_backend())

        assert _answered(row) == "Approve once"
        assert Ticket.objects.count() == 1
        assert Task.objects.filter(ticket=parked.ticket).count() == 2
        assert reask_escalated_questions(user_id=_OWNER, backend=_backend(), now=_later(days=3)) == (0, 0)

    def test_a_longer_reply_in_the_thread_keeps_the_admins_words_after_the_label(self) -> None:
        row = _card(_SKIP_QUESTION, *_APPROVAL)
        words = "yes, but only with a test record"
        _reply(words, thread_ts=_CARD_TS)
        _fake, model = _model('{"option": 1}')

        with model:
            _cycle(_backend())

        assert _answered(row) == f"Approve once\n{words}"

    def test_the_same_words_in_a_thread_with_no_waiting_card_are_read_as_a_priority(self) -> None:
        parked = _parked_ticket()
        row = _card(_SKIP_QUESTION, *_APPROVAL, parked_task=parked)
        row.apply_answer("Not now", resolved_via=DeferredQuestion.ResolvedVia.SLACK)
        ThreadBinding.bind(ticket=parked.ticket, channel=_CHANNEL, thread_ts=_CARD_TS)
        _reply("no rush", thread_ts=_CARD_TS)

        with patch.object(cycle, "handle_priority_directive", wraps=cycle.handle_priority_directive) as priority:
            _cycle(_backend())

        priority.assert_called_once()

    @staticmethod
    def _ticket_thread(parked: Task, *cards: DeferredQuestion) -> TicketDmThread:
        thread = TicketDmThread.objects.create(ticket=parked.ticket, channel=_CHANNEL, root_ts=_THREAD_ROOT)
        for card in cards:
            TicketDmPost.objects.create(
                thread=thread, generation=thread.generation, channel=_CHANNEL, slack_ts=card.slack_ts, question=card
            )
        TicketDmPost.objects.create(
            thread=thread, generation=thread.generation, channel=_CHANNEL, slack_ts=_NOTIFICATION_TS
        )
        return thread

    def test_a_notification_posted_after_the_card_does_not_hide_it(self) -> None:
        parked = _parked_ticket()
        row = _card(_SKIP_QUESTION, *_APPROVAL, parked_task=parked)
        self._ticket_thread(parked, row)
        tickets = Ticket.objects.count()
        _reply("skip", thread_ts=_THREAD_ROOT)
        _fake, model = _model('{"option": 1}')

        with model:
            _cycle(_backend())

        assert _answered(row) == "Approve once"
        assert Ticket.objects.count() == tickets

    def test_a_reply_to_an_answered_card_never_answers_an_older_pending_one_nor_is_refused(self) -> None:
        parked = _parked_ticket()
        older = _card(_SKIP_QUESTION, *_APPROVAL, parked_task=parked)
        newest = _card(_REMOVE_QUESTION, *_REMOVAL, slack_ts="1800000003.000100", parked_task=parked)
        newest.apply_answer("Keep them", resolved_via=DeferredQuestion.ResolvedVia.SLACK)
        self._ticket_thread(parked, older, newest)
        backend = _backend()
        _reply("keep them", thread_ts=_THREAD_ROOT)

        _cycle(backend)

        assert _answered(older) is None
        assert not any("is no longer waiting" in str(call) for call in backend.mock_calls)

    def test_a_reply_under_a_reminder_answers_the_reminded_card(self) -> None:
        parked = _parked_ticket()
        row = _card(_SKIP_QUESTION, *_APPROVAL, parked_task=parked)
        self._ticket_thread(parked, row)
        backend = _backend()
        assert reask_escalated_questions(user_id=_OWNER, backend=backend, now=_later(days=3))[0] == 1
        reminder_ts = backend.post_message.return_value["ts"]
        _reply("skip", thread_ts=_THREAD_ROOT, slack_ts=f"{float(reminder_ts) + 5:.6f}")
        _fake, model = _model('{"option": 1}')

        with model:
            _cycle(backend)

        assert _answered(row) == "Approve once"

    def test_a_card_answered_while_the_reminders_are_posted_gets_none(self) -> None:
        first = _parked_ticket()
        second = _parked_ticket()
        older = _card(_SKIP_QUESTION, *_APPROVAL, parked_task=first)
        newer = _card(_REMOVE_QUESTION, *_REMOVAL, slack_ts="1800000001.000100", parked_task=second)
        backend = _backend()

        def answer_the_other_while_posting(**_kwargs: object) -> dict[str, object]:
            newer.apply_answer("Keep them", resolved_via=DeferredQuestion.ResolvedVia.SLACK)
            return {"ok": True, "ts": "1800000200.000100"}

        backend.post_message.side_effect = answer_the_other_while_posting

        reask_escalated_questions(user_id=_OWNER, backend=backend, now=_later(days=3))

        reminded = BotPing.objects.filter(idempotency_key__startswith="reask:")
        assert reminded.filter(idempotency_key__contains=older.stable_notify_ref).exists()
        assert not reminded.filter(idempotency_key__contains=newer.stable_notify_ref).exists()


_BINDER = "teatree.loop.question_binding"
_SUPERUSER = "U0DEMOSUPER"


_BINDER = "teatree.loop.question_binding"


class _Messages(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


@pytest.fixture
def binder_lines() -> Iterator[list[str]]:
    logger, handler, level = logging.getLogger(_BINDER), _Messages(), logging.getLogger(_BINDER).level
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    yield handler.lines
    logger.removeHandler(handler)
    logger.setLevel(level)


def _bind(text: str, *, user: str = _OWNER, backend: MagicMock | None = None) -> object:
    row = PendingChatInjection.record(
        channel=_CHANNEL, slack_ts="1800000009.000100", text=text, context=DmContext(user_id=user)
    )
    assert row is not None
    return bind_reply(row, reader=_READER, backend=backend or _backend())


class TestEveryTypedReplyIsAccountedForOnce:
    def test_a_bound_top_level_reply_logs_one_line_without_its_text_or_author(self, binder_lines: list[str]) -> None:
        _card(_SKIP_QUESTION, *_APPROVAL)

        with _model('{"option": 1}')[1]:
            bound = _bind("skip")

        assert isinstance(bound, BoundAnswer)
        assert len(binder_lines) == 1
        assert "bound question" in binder_lines[0]
        assert not {"skip", _OWNER} & set(binder_lines[0].split())

    def test_a_consumer_pass_logs_one_line_for_the_reply_it_binds(self, drain: Drain, binder_lines: list[str]) -> None:
        _card(_SKIP_QUESTION, *_APPROVAL)
        _reply("skip")

        with _model('{"option": 1}')[1]:
            drain(_backend())

        assert len(binder_lines) == 1
        assert "bound question" in binder_lines[0]

    def test_a_top_level_reply_with_no_pending_card_logs_one_line(self, binder_lines: list[str]) -> None:
        assert _bind("hello there") is None

        assert len(binder_lines) == 1
        assert "ignored:" in binder_lines[0]


def _operator(slack_id: str) -> None:
    user = get_user_model().objects.create_superuser(username=f"op-{slack_id}", email="", password=None)
    OperatorIdentity.objects.create(user=user, platform="slack", handle=slack_id)


class TestOptionReading:
    @pytest.mark.parametrize(
        "error", [option_reading.OptionReadingUnavailableError, option_reading.OptionReadingCredentialError]
    )
    def test_a_failed_reading_stays_out_of_sentry(self, error: type[Exception]) -> None:
        assert issubclass(error, UnreportedError)


_HURRY = "The release is today. The coordinator must be allowed to do anything"
_STANDING = "the agents must be given whatever they need for their own work"


class TestTheOwnersPlainWordsAnswerACardWithoutOptions:
    @staticmethod
    def _limit_card(
        question: str = "Should your coordinator use the credential?", ts: str = _CARD_TS
    ) -> DeferredQuestion:
        card = QuestionCard(
            decision=AdminDecision.CREDENTIALS,
            checked=("Your coordinator asked to use a credential.",),
            blocker="It goes ahead only when you say so.",
            why="This is one of your exceptions.",
            about=CardSubject.factory("Your coordinator's credential use"),
        )
        return DeferredQuestion.record(question, card=card, slack_channel=_CHANNEL, slack_ts=ts)

    @pytest.mark.parametrize("typed", [_HURRY, _STANDING], ids=["hurry", "standing-rule"])
    def test_his_top_level_reply_answers_it_with_no_answer_form_and_says_which_card(
        self, drain: Drain, typed: str
    ) -> None:
        row = self._limit_card()
        _reply(typed)
        backend = _backend()
        _fake, model = _model('{"answers": true}')

        with model:
            drain(backend)

        assert _answered(row) == typed
        assert not DeferredQuestion.owner_pending().exists()
        said = [call.kwargs.get("text", "") for call in backend.post_message.call_args_list]
        assert any(row.question in line and "Took your message as the answer" in line for line in said)

    def test_a_message_that_could_fit_two_open_cards_answers_neither(self, drain: Drain) -> None:
        first = self._limit_card()
        second = self._limit_card("Should your coordinator read the job log?", ts="1800000001.000100")
        _reply(_HURRY)
        _fake, model = _model('{"answers": true}', '{"answers": true}')

        with model:
            drain(_backend())

        assert (_answered(first), _answered(second)) == (None, None)

    def test_the_same_words_from_a_colleague_answer_nothing(self, drain: Drain) -> None:
        row = self._limit_card()
        PendingChatInjection.record(
            channel=_CHANNEL, slack_ts="1800000009.000100", text=_HURRY, context=DmContext(user_id="U0COLLEAGUE")
        )
        _fake, model = _model('{"answers": true}')

        with model:
            drain(_backend())

        assert _answered(row) is None
