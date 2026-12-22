"""A typed reply to a card read by the decision model when the setting lets it decide, else by the language model."""

import json
from collections.abc import Iterator
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.test import TestCase
from django.utils import timezone

from teatree.agents import one_shot
from teatree.agents.decision import Kind
from teatree.core.modelkit.card_option import CardOption
from teatree.core.models import DeferredQuestion, PendingChatInjection
from teatree.loop.inbound_reading import InboundIntent, InboundReading, ReadingSource
from teatree.ops.models import Operator
from teatree.owner_asks import option_reading
from teatree.owner_asks.option_reading import answer_in_words, picked_option
from tests._decision_model_kit import (
    REQUEST_TOKENS_AT_MOST,
    DecisionModelStub,
    backend_tokens,
    choosing,
    recorded_rows,
    trusted,
)
from tests._owner_aliases import register_owner_aliases
from tests.factories import IncomingEventFactory, TaskFactory, TicketFactory

OPTIONS = (
    CardOption("run again", "Start the nightly job once more."),
    CardOption("keep it off", "Leave the nightly job stopped.", recommended=True),
)


@pytest.fixture(scope="module", autouse=True)
def _a_previous_case_left_the_worker_cooling_down() -> Iterator[None]:
    previous = option_reading.TurnCooldown(option_reading.TURN_COOLDOWN_SECONDS, clock=lambda: 0.0)
    previous.start()
    with patch.object(option_reading, "turn_cooldown", previous):
        yield


def _card(question: str = "The nightly job failed twice. Run it again?") -> DeferredQuestion:
    return DeferredQuestion(question=question, audience=DeferredQuestion.Audience.ADMIN_QUESTION)


def _instruction(_text: str) -> InboundReading:
    return InboundReading(InboundIntent.INSTRUCTION, answerable=False, work_summary="", source=ReadingSource.MODEL)


class TestTheOptionAReplyMeans(TestCase):
    def test_a_sure_decision_model_picks_the_option_and_the_language_model_is_not_asked(self) -> None:
        sure = choosing("2", {"1": 0.02, "2": 0.96, "3": 0.02})

        with (
            trusted(Kind.OPTION),
            DecisionModelStub(sure).serving("yes") as model,
            patch.object(one_shot, "run_one_shot_strict") as llm,
        ):
            picked = picked_option("leave it for now", _card(), OPTIONS)

        assert picked == OPTIONS[1]
        llm.assert_not_called()
        body = model.bodies[0]
        assert "Owner's reply: leave it for now" in body["state"]
        assert list(body["questions"]["decision"]["criteria"]) == ["run again", "keep it off", "unclear"]

    def test_an_unsure_decision_model_leaves_the_reply_to_the_language_model(self) -> None:
        unsure = choosing("2", {"1": 0.4, "2": 0.6})

        with (
            DecisionModelStub(unsure).serving("yes"),
            patch.object(one_shot, "run_one_shot_strict", return_value='{"option": 1}') as llm,
        ):
            picked = picked_option("leave it for now", _card(), OPTIONS)

        assert picked == OPTIONS[0]
        llm.assert_called_once()
        assert (recorded_rows()[0]["llm_choice"], recorded_rows()[0]["model_choice"]) == (1, 2)

    def test_only_the_language_model_is_told_which_option_is_advised(self) -> None:
        unsure = choosing("1", {"1": 0.5, "2": 0.5})

        with (
            DecisionModelStub(unsure).serving("yes") as model,
            patch.object(one_shot, "run_one_shot_strict", return_value='{"option": 2}') as llm,
        ):
            picked_option("the quieter one", _card(), OPTIONS)

        assert "recommended" not in json.dumps(model.bodies[0]).casefold()
        prompt, spec = llm.call_args.args
        assert "2. keep it off - Leave the nightly job stopped. (recommended)" in prompt
        assert "the option marked (recommended)" in spec.system_prompt

    def test_options_the_model_cannot_tell_apart_go_to_the_language_model_alone(self) -> None:
        twins = (CardOption("go", "One way."), CardOption("go", "Another way."))

        with (
            DecisionModelStub().serving("yes") as model,
            patch.object(one_shot, "run_one_shot_strict", return_value='{"option": 2}'),
        ):
            picked = picked_option("the second", _card(), twins)

        assert (picked, model.requests) == (twins[1], [])


class TestTheDecisionModelReadsTheWholeRecord(TestCase):
    def test_the_card_its_ticket_topic_thread_and_past_answers_up_to_the_reply_and_nothing_later(self) -> None:
        register_owner_aliases("acme")
        now = timezone.now()
        ticket = TicketFactory(
            issue_url="https://forge.example.invalid/acme/app/issues/7",
            short_description="Nightly export job",
            extra={"issue_title": "The nightly export stops halfway", "unrelated": "left out"},
        )
        DeferredQuestion.objects.create(
            question="Restart the export after the disk was cleaned?",
            audience=DeferredQuestion.Audience.ADMIN_QUESTION,
            topic_key="ticket:7",
            created_at=now - timedelta(days=2),
            answered_at=now - timedelta(days=2),
            answer_text="restart it",
        )
        DeferredQuestion.objects.create(
            question="Merge the docs fix?",
            audience=DeferredQuestion.Audience.ADMIN_QUESTION,
            options_json=json.dumps([{"label": "merge", "recommended": True}, {"label": "hold"}]),
            answered_at=now - timedelta(days=1),
            answer_text="merge",
            resolved_via=DeferredQuestion.ResolvedVia.SLACK,
        )
        Operator.objects.create(gitlab_handle="owner", role="admin", slack_id="U0OWNER")
        IncomingEventFactory(
            actor="U0OWNER",
            body="ship it, the review is done",
            received_at=now - timedelta(days=1, minutes=1),
        )
        card = DeferredQuestion.objects.create(
            question="The nightly job failed twice. Run it again?",
            audience=DeferredQuestion.Audience.ADMIN_QUESTION,
            options_json=json.dumps([option.as_dict() for option in OPTIONS]),
            evidence={"failed_runs": 2},
            topic_key="ticket:7",
            slack_channel="D1",
            slack_ts="500.1",
            parked_task=TaskFactory(ticket=ticket),
        )
        for ts, text, moment in (
            ("400.1", "the disk is full again", now - timedelta(hours=7)),
            ("490.1", "I cleaned the disk this morning", now - timedelta(hours=1)),
            ("600.1", "a message after the reply", now + timedelta(hours=1)),
            ("495.1", "log line " * 300, now - timedelta(minutes=30)),
        ):
            PendingChatInjection.objects.create(channel="D1", slack_ts=ts, text=text, received_at=moment)
        PendingChatInjection.objects.create(
            channel="D1", slack_ts="491.1", user_id="U0COLLEAGUE", text="a colleague's view", received_at=now
        )

        with (
            DecisionModelStub(choosing("1", {"1": 0.9})).serving("assess") as model,
            patch.object(one_shot, "run_one_shot_strict", return_value='{"option": 1}'),
        ):
            picked_option("push it", card, OPTIONS)

        (body,) = model.bodies
        state = body["state"]
        for recorded in (
            '"failed_runs": 2',
            "The nightly export stops halfway",
            "Nightly export job",
            "Restart the export after the disk was cleaned? -> restart it",
            "I cleaned the disk this morning",
            "options: merge, hold | owner wrote: ship it, the review is done | settled: merge",
        ):
            assert recorded in state
        for left_out in (
            "left out",
            "the disk is full again",
            "a message after the reply",
            "recommended",
            "a colleague's view",
        ):
            assert left_out not in state
        assert state.endswith("Owner's reply: push it")
        assert body["questions"]["decision"]["instructions"].startswith("Which option does the owner's reply choose?")
        assert "log line " * 200 in state
        assert "log line " * 300 not in state
        assert recorded_rows()[0]["cut"] is True

    def test_a_thread_longer_than_the_window_keeps_its_newest_messages_and_the_reply_inside_it(self) -> None:
        now = timezone.now()
        card = DeferredQuestion.objects.create(
            question="The nightly job failed twice. Run it again?",
            audience=DeferredQuestion.Audience.ADMIN_QUESTION,
            options_json=json.dumps([option.as_dict() for option in OPTIONS]),
            slack_channel="D1",
            slack_ts="500.1",
        )
        for number in range(120):
            PendingChatInjection.objects.create(
                channel="D1",
                slack_ts=f"{400 + number}.1",
                text=f"message {number:03} " + "log line " * 210,
                received_at=now - timedelta(minutes=200 - number),
            )

        with (
            DecisionModelStub(choosing("1", {"1": 0.9})).serving("assess") as model,
            patch.object(one_shot, "run_one_shot_strict", return_value='{"option": 1}'),
        ):
            picked_option("push it", card, OPTIONS)

        (body,) = model.bodies
        assert backend_tokens(body) <= REQUEST_TOKENS_AT_MOST
        assert body["state"].endswith("Owner's reply: push it")
        assert "message 119 " in body["state"]
        assert "message 000 " not in body["state"]

    def test_the_text_of_a_ticket_outside_the_owners_namespace_never_reaches_the_model(self) -> None:
        register_owner_aliases("someone-else")
        ticket = TicketFactory(
            issue_url="https://forge.example.invalid/company/app/issues/8",
            short_description="Quarterly report export",
            extra={"issue_title": "The quarterly report misses a column"},
        )
        card = DeferredQuestion.objects.create(
            question="The report job failed. Run it again?",
            options_json=json.dumps([option.as_dict() for option in OPTIONS]),
            parked_task=TaskFactory(ticket=ticket),
        )

        with (
            DecisionModelStub(choosing("1", {"1": 0.9})).serving("assess") as model,
            patch.object(one_shot, "run_one_shot_strict", return_value='{"option": 1}'),
        ):
            picked_option("push it", card, OPTIONS)

        (body,) = model.bodies
        assert "https://forge.example.invalid/company/app/issues/8" in body["state"]
        assert "Quarterly report export" not in body["state"]
        assert "misses a column" not in body["state"]


class TestWhetherAReplySettlesACardWithoutButtons(TestCase):
    def test_a_sure_decision_model_settles_it_and_the_language_model_is_not_asked(self) -> None:
        sure = choosing("1", {"1": 0.95, "2": 0.03, "3": 0.02})
        card = _card("Which branch should the hotfix target?")

        with (
            trusted(Kind.SETTLES),
            DecisionModelStub(sure).serving("yes") as model,
            patch.object(one_shot, "run_one_shot_strict") as llm,
        ):
            answered = answer_in_words("the release branch", card, reader=_instruction, live_options=None)

        assert answered == "the release branch"
        llm.assert_not_called()
        body = model.bodies[0]
        assert body["state"].endswith("Owner's reply: the release branch")
        assert list(body["questions"]["decision"]["criteria"]) == ["settled", "open", "unclear"]
