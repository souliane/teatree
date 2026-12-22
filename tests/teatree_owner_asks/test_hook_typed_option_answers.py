# test-path: cross-cutting — the owner-asks reading reached through the loop's answer binding.
import json
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase

from teatree.agents import one_shot
from teatree.core.models import DeferredQuestion
from teatree.core.models.question_text import options_digest
from teatree.loop.inbound_reading import InboundIntent
from teatree.loop.question_binding import resolve_answer
from tests._h3_hook_kit import discovery_failing, without_hook

OPTIONS = [
    {"label": "Approve once", "description": "I skip the browser test this time."},
    {"label": "Not now", "description": "I run the browser test first."},
]


def reader(_text: str) -> SimpleNamespace:
    return SimpleNamespace(intent=InboundIntent.INSTRUCTION)


def owner_card() -> DeferredQuestion:
    return DeferredQuestion(
        question="May I skip the browser test once?",
        audience=DeferredQuestion.Audience.ADMIN_QUESTION,
        options_json=json.dumps(OPTIONS),
        options_hash=options_digest(OPTIONS),
    )


class TestTypedOptionAnswerHooks(SimpleTestCase):
    def test_the_first_word_of_one_label_answers_with_that_option(self) -> None:
        assert resolve_answer("approve", owner_card(), reader=reader) == "Approve once"

    def test_a_reply_that_names_no_option_answers_nothing_though_the_model_reads_option_zero(self) -> None:
        with patch.object(one_shot, "run_one_shot_strict", return_value='{"option": 0}') as turn:
            assert resolve_answer("I am not sure, please ask the coordinator", owner_card(), reader=reader) is None
        turn.assert_called_once()

    def test_without_the_hook_only_a_recorded_label_answers_an_owner_card(self) -> None:
        with without_hook("answer_in_words"):
            assert resolve_answer("approve", owner_card(), reader=reader) is None
            assert resolve_answer("not now", owner_card(), reader=reader) == "Not now"

    def test_failing_overlay_discovery_leaves_core_to_read_the_reply(self) -> None:
        with discovery_failing():
            assert resolve_answer("approve", owner_card(), reader=reader) is None
