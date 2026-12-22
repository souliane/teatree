import json
from unittest.mock import patch

import pytest

from teatree.core.models.question_text import options_digest
from teatree.loop.question_binding import resolve_answer
from teatree.owner_asks import option_reading
from teatree.started_tickets.admin_answer import chosen_option
from tests.teatree_owner_asks.test_hook_typed_option_answers import OPTIONS, owner_card, reader


@pytest.mark.usefixtures("on_the_built_in_overlay")
def test_a_delegated_reply_uses_the_recommended_option_without_consulting_the_model() -> None:
    question = owner_card()
    options = [{**OPTIONS[0], "recommended": True}, OPTIONS[1]]
    question.options_json = json.dumps(options)
    question.options_hash = options_digest(options)
    with patch.object(option_reading, "_model_choice", return_value=2) as model:
        assert resolve_answer("Your call!", question, reader=reader) == "Approve once"
    model.assert_not_called()


@pytest.mark.usefixtures("on_the_built_in_overlay")
def test_raw_delegation_matches_the_slack_reader_when_options_have_changed() -> None:
    question = owner_card()
    options = [{**OPTIONS[0], "recommended": True}, OPTIONS[1]]
    question.options_json = json.dumps(options)
    question.answer_text = "Your call!"

    assert resolve_answer(question.answer_text, question, reader=reader) is None
    assert chosen_option(question) is None

    question.options_hash = options_digest(options)
    chosen = chosen_option(question)
    assert chosen is not None
    assert chosen.label == resolve_answer(question.answer_text, question, reader=reader)
