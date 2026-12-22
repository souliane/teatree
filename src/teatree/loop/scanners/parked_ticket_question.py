"""Chase every blocked ticket with one list card, and carry out the admin's answer to it."""

from collections.abc import Callable
from dataclasses import dataclass

from teatree.core.factory.parked_ticket_decision import (
    apply_retire_answers,
    apply_try_again_answers,
    chase_parked_tasks,
    listed_tasks,
    release_undecided_answers,
)
from teatree.core.models import Task
from teatree.loop.scanners.base import ScanSignal


@dataclass(slots=True)
class ParkedTicketQuestionScanner:
    name: str = "parked_ticket_question"
    tasks: Callable[[], list[Task]] = listed_tasks

    def scan(self) -> list[ScanSignal]:
        release_undecided_answers()
        listed = self.tasks()
        if apply_retire_answers(listed) + apply_try_again_answers():
            listed = self.tasks()
        chase_parked_tasks(listed)
        return []
