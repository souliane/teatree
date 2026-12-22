"""Part tasks hold, run in and release their own checkouts, so three of them work at once."""

import tempfile
from datetime import timedelta
from pathlib import Path

from django.test import TestCase
from django.utils import timezone

from teatree.agents._runner_options import SpawnOverrides, _build_options
from teatree.core.models import Task, Worktree
from teatree.core.models.ticket_worktree_checks import dispatch_worktree_path
from teatree.core.worktree.checkout_fence import claim_task_checkout_or_park
from teatree.core.worktree.occupancy import occupy_ticket_checkout, task_holder_id
from teatree.utils import git
from tests.teatree_core.task_parts._parts_kit import TICKET_BRANCH, PartedTicket, build_ticket, part_task, split

THREE = ("api=src/api/**", "ui=src/ui/**", "docs=docs/**")
NAMES = ("api", "ui", "docs")


class PartCheckoutTests(TestCase):
    def setUp(self) -> None:
        super().setUp()
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.parted: PartedTicket = build_ticket(Path(temporary.name))
        split(self.parted, *THREE)
        self.tasks = [part_task(self.parted, name) for name in NAMES]

    def _row_of(self, task: Task) -> Worktree:
        return Worktree.objects.get(pk=task.part.worktree_id)

    def test_three_parts_hold_their_own_checkouts_at_once_and_none_is_parked(self) -> None:
        parked = [claim_task_checkout_or_park(task) for task in self.tasks]

        assert [attempt.error if attempt else None for attempt in parked] == [None, None, None]
        assert {self._row_of(task).occupied_by for task in self.tasks} == {task_holder_id(task) for task in self.tasks}
        assert Worktree.objects.get(branch=TICKET_BRANCH).occupied_by == ""

    def _unseat(self) -> None:
        Task.objects.filter(ticket=self.parted.ticket).update(admitted_at=None)

    def test_the_parts_not_yet_seated_are_still_admitted_while_a_sibling_holds_its_checkout(self) -> None:
        self._unseat()
        waiting = Task.objects.waiting_for_admission().filter(ticket=self.parted.ticket)
        assert set(waiting.values_list("pk", flat=True)) == {task.pk for task in self.tasks}
        claimed = self.tasks[0]

        with occupy_ticket_checkout(claimed.ticket, holder=task_holder_id(claimed), holder_session="s1"):
            still_waiting = set(waiting.values_list("pk", flat=True))

        assert still_waiting == {task.pk for task in self.tasks[1:]}

    def test_a_task_of_the_ticket_itself_waits_behind_its_own_held_checkout_and_no_part_does(self) -> None:
        whole = Task.objects.create(ticket=self.parted.ticket, session=self.tasks[0].session, phase="coding")
        self._unseat()
        waiting = Task.objects.waiting_for_admission().filter(ticket=self.parted.ticket)
        Worktree.objects.filter(branch=TICKET_BRANCH).update(
            occupied_by="task:0", occupancy_expires_at=timezone.now() + timedelta(hours=1)
        )

        assert set(waiting.values_list("pk", flat=True)) == {task.pk for task in self.tasks}
        assert whole.pk not in waiting.values_list("pk", flat=True)

    def test_a_part_runs_in_its_own_checkout_and_holds_only_that_one(self) -> None:
        task = self.tasks[1]

        with occupy_ticket_checkout(task.ticket, holder=task_holder_id(task), holder_session="s1") as path:
            assert path == str(self.parted.part_checkout("ui"))
            assert self._row_of(task).occupied_by == task_holder_id(task)
            assert Worktree.objects.exclude(pk=self._row_of(task).pk).filter(occupied_by__gt="").count() == 0

        assert self._row_of(task).occupied_by == ""

    def test_the_agent_of_a_part_is_started_in_its_own_checkout(self) -> None:
        for task, name in zip(self.tasks, NAMES, strict=True):
            options = _build_options(task, "ctx", phase="coding", skills=[], overrides=SpawnOverrides())

            assert options.cwd == str(self.parted.part_checkout(name))

    def test_a_missing_part_checkout_never_falls_back_to_the_ticket_checkout(self) -> None:
        task = self.tasks[0]
        assert git.worktree_remove(str(self.parted.checkout), str(self.parted.part_checkout("api")))

        assert dispatch_worktree_path(task.ticket) == str(self.parted.checkout)
        parked = claim_task_checkout_or_park(task)

        assert parked is not None
        assert "api" in parked.error
        assert Worktree.objects.get(branch=TICKET_BRANCH).occupied_by == ""
