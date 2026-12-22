"""A run that works in a checkout waits for it, makes the one nobody makes, and is parked when there is none."""

from collections.abc import Iterator
from unittest.mock import patch

from django.test import TestCase

from teatree.agents.checkout_first import missing_checkout_reason
from teatree.core.models import Task, Ticket
from teatree.core.runners.base import RunnerResult
from tests.factories import TaskFactory, TicketFactory

_HOME = "teatree.agents.checkout_first"


class TestARunThatWorksInACheckout(TestCase):
    def setUp(self) -> None:
        self.enterContext(patch(f"{_HOME}.in_control_plane", return_value=True))
        self.enterContext(patch(f"{_HOME}.time.sleep"))
        self.make = self.enterContext(
            patch(f"{_HOME}.check_out_named_repos", return_value=RunnerResult(ok=False, detail="no remote answered"))
        )

    def _task(self, phase: str = "coding", **fields: object) -> Task:
        ticket = TicketFactory.create(**{"role": Ticket.Role.AUTHOR, "repos": ["shop"], **fields})
        return TaskFactory.create(ticket=ticket, phase=phase)

    def _paths(self, *paths: str) -> None:
        answers: Iterator[str] = iter(paths)
        self.enterContext(patch(f"{_HOME}.task_checkout_path", side_effect=lambda _task: next(answers)))

    def test_waits_for_the_checkout_another_job_is_making(self) -> None:
        self._paths("", "", "/work/12-cart/shop")

        assert missing_checkout_reason(self._task()) == ""
        self.make.assert_not_called()

    def test_makes_the_checkout_nobody_makes(self) -> None:
        self._paths("", "/work/12-cart/shop")

        assert missing_checkout_reason(self._task(), wait_seconds=0) == ""
        self.make.assert_called_once()

    def test_says_why_there_is_none(self) -> None:
        self._paths("", "")

        assert "no remote answered" in missing_checkout_reason(self._task(), wait_seconds=0)

    def test_a_run_that_needs_none_starts_at_once(self) -> None:
        self._paths()

        for task in (self._task("planning"), self._task(repos=[]), self._task(role=Ticket.Role.REVIEWER)):
            assert missing_checkout_reason(task, wait_seconds=0) == ""
