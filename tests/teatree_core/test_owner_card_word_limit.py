"""An owner card the model words past the word limit is cut to fit and posted, never held back unposted."""

import json
from dataclasses import replace
from unittest.mock import MagicMock, patch

import pytest

from teatree.core.modelkit.card_subject import CardSubject
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import MAX_WORDS, CardOption, QuestionCard, plain_text, word_count
from teatree.core.models import DeferredQuestion
from teatree.core.owner_question_message import render_text
from teatree.loop.scanners.deferred_question_poster import DeferredQuestionPosterScanner

RECORDED_QUESTION = "Keep going?"
QUESTION = (
    "Should the factory keep this stopped piece of work parked, start it again, close it or hand it to a colleague?"
)
LONG_QUESTION = (
    "Should we keep it as it is or not, and if not, do we stop it, drop it, or give it to one of the team to do as they"
    " see fit now?"
)
WHY_SENTENCE = (
    "The same step failed twice in a row and the factory has no recorded rule that says which of these four ways is"
    " right for work that stopped like this one did today"
)
CARD = QuestionCard(
    about=CardSubject.factory("The widget rollout plan"),
    decision=AdminDecision.PUBLIC_POST,
    checked=("The work stopped twice at the same step.",),
    blocker="Only you can choose what happens to stopped work.",
    why="Only you can choose.",
    options=(
        CardOption(
            "Wait",
            "I keep waiting and check it again tomorrow morning, then remind you here once more.",
            recommended=True,
        ),
        CardOption(
            "Restart",
            "I start the work again from the plan you approved and report back when the new attempt finishes or stops.",
        ),
        CardOption(
            "Drop",
            "I close the work, keep the branch as it is and stop sending reminders about it to you or anyone else.",
        ),
        CardOption(
            "Hand over",
            "I leave a short note for a colleague with what was done and what is left, then stop working on it myself.",
        ),
    ),
)


def _why(words: int) -> str:
    return " ".join(WHY_SENTENCE.split()[:words]) + "."


def _shown_words(question: str, why: str) -> int:
    return word_count(plain_text(replace(CARD, why=why).view(question)))


def _post(question: str, why: str) -> tuple[DeferredQuestion, MagicMock]:
    row = DeferredQuestion.record(RECORDED_QUESTION, dedupe_marker="word-limit:1", card=CARD)
    backend = MagicMock()
    backend.open_dm.return_value = "D-USER"
    backend.post_message.return_value = {"ok": True, "ts": "1700000000.000000"}
    backend.get_permalink.return_value = "https://acme.slack.com/archives/D-USER/p1700000000000000"
    answer = json.dumps({"decide": "ask", "reason": "needs them", "question": question, "why": why})
    with patch("teatree.loop.owner_card_composer._model_turn", lambda _facts, **_kwargs: answer):
        DeferredQuestionPosterScanner(backend=backend, user_id="U_ME").scan()
    row.refresh_from_db()
    return row, backend


def _posted_text(backend: MagicMock) -> str:
    return str(backend.post_message.call_args.kwargs.get("text") or backend.post_message.call_args.args)


class TestOwnerCardWordLimit:
    @pytest.mark.django_db
    def test_a_card_of_142_words_is_posted_with_its_why_whole(self) -> None:
        why = _why(22)
        assert _shown_words(QUESTION, why) == 142

        row, backend = _post(QUESTION, why)

        assert row.slack_ts
        assert row.audience == DeferredQuestion.Audience.ADMIN_QUESTION
        assert "composition_failures" not in row.evidence
        assert row.evidence["composed_question"] == QUESTION
        assert row.evidence["why"] == why
        assert why in _posted_text(backend)
        assert "..." not in _posted_text(backend)

    @pytest.mark.django_db
    def test_a_card_of_130_words_with_its_checked_facts_is_posted_unchanged(self) -> None:
        why = _why(10)
        assert _shown_words(QUESTION, why) == 130

        row, backend = _post(QUESTION, why)

        assert row.slack_ts
        assert "composition_failures" not in row.evidence
        assert row.evidence["why"] == why
        assert row.evidence["composed_question"] == QUESTION
        assert why in _posted_text(backend)

    @pytest.mark.django_db
    def test_a_model_question_too_long_on_its_own_falls_back_to_the_recorded_question(self) -> None:
        assert len(LONG_QUESTION) <= 160
        assert _shown_words(LONG_QUESTION, "Only.") > MAX_WORDS

        row, _backend = _post(LONG_QUESTION, _why(16))

        assert row.slack_ts
        assert "composition_failures" not in row.evidence
        assert row.evidence["composed_question"] == RECORDED_QUESTION
        assert word_count(render_text(row)) <= MAX_WORDS

    @pytest.mark.django_db
    def test_a_card_with_another_problem_is_still_not_posted(self) -> None:
        row, backend = _post("Should I retry ticket 5687 now?", _why(16))

        assert not row.slack_ts
        assert row.evidence["composition_failures"] == 1
        backend.post_message.assert_not_called()
