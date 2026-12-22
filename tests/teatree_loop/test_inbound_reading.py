import pytest
from django.test import TestCase

from teatree.agents.decision import Kind, Writer
from teatree.agents.judge import judge
from teatree.agents.one_shot import OneShotError, OneShotSpec
from teatree.loop.inbound_reading import InboundIntent, ReadingSource, intent_question, read_inbound
from tests._decision_model_kit import DecisionModelStub, choosing, recorded_rows, trusted


def test_an_inbound_message_is_read_on_the_balanced_tier() -> None:
    specs: list[OneShotSpec] = []

    def one_shot(_prompt: str, spec: OneShotSpec) -> None:
        specs.append(spec)

    read_inbound("can you look at the release notes?", one_shot=one_shot)

    assert [spec.tier for spec in specs] == ["balanced"]


class TestTheDecisionModelReadsAMessage(TestCase):
    def test_a_sure_reading_that_needs_no_work_is_the_decision_models(self) -> None:
        sure = choosing("5", {"5": 0.97, "6": 0.02, "7": 0.01})
        specs: list[OneShotSpec] = []

        with trusted(Kind.INTENT), DecisionModelStub(sure).serving("yes"):
            asked = intent_question("the staging box restarted overnight", writer=Writer.OWNER)
            reading = judge(asked, ask=lambda _p, spec: specs.append(spec)).value

        assert (reading.intent, reading.source, reading.work_summary, specs) == (
            InboundIntent.FYI,
            ReadingSource.DECISION_MODEL,
            "",
            [],
        )

    def test_a_reading_that_implies_work_is_the_language_models_however_sure_the_model_is(self) -> None:
        sure = choosing("3", {"3": 0.99, "7": 0.01})
        answer = '{"intent": "instruction", "answerable": false, "work_summary": "fix the rounding", "rationale": "x"}'

        with trusted(Kind.INTENT), DecisionModelStub(sure).serving("yes"):
            reading = judge(
                intent_question("the rounding is still wrong", writer=Writer.OWNER), ask=lambda _p, _s: answer
            ).value

        assert (reading.intent, reading.source, reading.work_summary) == (
            InboundIntent.INSTRUCTION,
            ReadingSource.MODEL,
            "fix the rounding",
        )
        assert recorded_rows()[0]["llm_choice"] == recorded_rows()[0]["model_choice"]

    def test_a_failed_llm_turn_still_leaves_the_comparison_on_record(self) -> None:
        sure = choosing("5", {"5": 0.97, "7": 0.03})
        failed = OneShotError("TimeoutError", "timeout")

        def failing(_prompt: str, _spec: OneShotSpec) -> None:
            raise failed

        with DecisionModelStub(sure).serving("assess") as model, pytest.raises(OneShotError):
            judge(intent_question("the staging box restarted overnight", writer=Writer.OWNER), ask=failing)

        assert len(model.requests) == 1
        assert (recorded_rows()[0]["llm_choice"], recorded_rows()[0]["model_choice"]) == (None, 5)

    def test_a_reply_read_without_its_sender_never_reaches_the_decision_model(self) -> None:
        sure = choosing("5", {"5": 0.97, "7": 0.03})
        answer = '{"intent": "fyi", "answerable": false, "work_summary": "", "rationale": "news"}'

        with trusted(Kind.INTENT), DecisionModelStub(sure).serving("yes") as model:
            reading = read_inbound("the staging box restarted overnight", one_shot=lambda _p, _s: answer)

        assert (reading.intent, reading.source, model.requests, recorded_rows()) == (
            InboundIntent.FYI,
            ReadingSource.MODEL,
            [],
            [],
        )
