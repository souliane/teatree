"""The run after one whose work never landed is told why it was refused; its retry reopens the row with no note of its own."""

import pytest

from teatree.agents.prompt import build_task_prompt
from teatree.core.models import Session, Task, TaskAttempt, Ticket

UNLANDED = "landing_unverified: no new commit on 12-fix-it — HEAD has not advanced past the base"


def _task_with_last_attempt(*, error: str, exit_code: int = 0) -> Task:
    ticket = Ticket.objects.create(overlay="t3-teatree", role=Ticket.Role.AUTHOR, state=Ticket.State.PR_OPENED)
    task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="shipping")
    TaskAttempt.objects.create(task=task, exit_code=exit_code, error=error)
    return task


@pytest.mark.django_db
class TestTheRunAfterAnUnlandedOneIsToldWhy:
    def test_the_brief_carries_the_refusal_text(self) -> None:
        prompt = build_task_prompt(_task_with_last_attempt(error=UNLANDED))

        assert "no new commit on 12-fix-it" in prompt
        assert "The previous run on this task was refused" in prompt

    def test_a_clean_last_attempt_carries_nothing(self) -> None:
        prompt = build_task_prompt(_task_with_last_attempt(error=""))

        assert "was refused before it was recorded" not in prompt

    def test_another_refusal_kind_is_left_to_its_own_corrective_note(self) -> None:
        prompt = build_task_prompt(_task_with_last_attempt(error="missing required evidence for phase 'shipping'"))

        assert "was refused before it was recorded" not in prompt

    def test_a_crash_with_the_same_words_is_not_a_refusal(self) -> None:
        prompt = build_task_prompt(_task_with_last_attempt(error=UNLANDED, exit_code=1))

        assert "was refused before it was recorded" not in prompt
