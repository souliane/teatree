import io
import re

import pytest
from django.core.management import call_command

from teatree.core.modelkit.card_subject import CardSubject
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import CardOption, QuestionCard
from teatree.core.models import DeferredQuestion

pytestmark = pytest.mark.django_db

ADMIN_QUESTION = "Which environment should the migration run in?"
INTERNAL_QUESTION = "loop-tick-timeout loop=intake"


def _list_questions() -> list[str]:
    out = io.StringIO()
    call_command("questions", "list", stdout=out, stderr=out)
    return out.getvalue().splitlines()


def _cells_of(lines: list[str], text: str) -> list[str]:
    line = next(line for line in lines if text in line)
    return [cell.strip() for cell in re.split(r"[│┃]", line.strip("│┃"))]


class TestQuestionsListAudience:
    def test_the_questions_table_says_which_rows_are_for_the_owner_and_which_are_internal(self) -> None:
        card = QuestionCard(
            decision=AdminDecision.ARCHITECTURE,
            checked=("Both environments accept the migration.",),
            blocker="Only the owner can choose.",
            why="The migration can run once.",
            options=(
                CardOption("staging", "run it in staging", recommended=True),
                CardOption("prod", "run it in prod"),
            ),
            about=CardSubject.factory("The widget rollout plan"),
        )
        DeferredQuestion.record(ADMIN_QUESTION, card=card)
        DeferredQuestion.record(INTERNAL_QUESTION, dedupe_marker=INTERNAL_QUESTION)

        lines = _list_questions()

        audience = _cells_of(lines, "Question").index("Audience")
        assert _cells_of(lines, ADMIN_QUESTION)[audience] == "owner"
        assert _cells_of(lines, INTERNAL_QUESTION)[audience] == "internal"
