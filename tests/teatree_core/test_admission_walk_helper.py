"""The setup helper that saves tasks without the admission walk."""

from unittest.mock import patch

import pytest

from tests._admission_walk import tasks_saved_without_admission_walk
from tests.factories import TaskFactory

pytestmark = pytest.mark.django_db


class TestTasksSavedWithoutAdmissionWalk:
    def test_a_task_saved_inside_the_block_runs_no_walk_and_one_saved_after_it_runs_one(self) -> None:
        with patch("teatree.core.task_dispatch.admit_waiting_tasks") as walk:
            with tasks_saved_without_admission_walk():
                TaskFactory()
            walks_inside = walk.call_count
            TaskFactory()

        assert (walks_inside, walk.call_count) == (0, 1)

    def test_the_walk_comes_back_when_the_block_raises(self) -> None:
        with patch("teatree.core.task_dispatch.admit_waiting_tasks") as walk:
            with pytest.raises(RuntimeError), tasks_saved_without_admission_walk():
                raise RuntimeError
            TaskFactory()

        assert walk.call_count == 1
