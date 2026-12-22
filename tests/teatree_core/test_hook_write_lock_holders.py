import pytest

from teatree.core.modelkit.task_failure_taxonomy import HALT_STAMP
from teatree.core.models import Task
from tests.teatree_core.test_write_lock_holders import _replanned_over_a_failed_coding_task

PLANNED = ("planning", Task.Status.COMPLETED)
FAILED_CODING = ("coding", Task.Status.FAILED)


class TestHookWriteLockHolders:
    @pytest.mark.django_db
    def test_the_replay_waits_for_a_failed_task_the_requeue_sweep_has_not_parked(self) -> None:
        ticket, _ = _replanned_over_a_failed_coding_task()

        Task.objects.replay_orphaned_transitions()

        assert list(ticket.tasks.order_by("pk").values_list("phase", "status")) == [FAILED_CODING, PLANNED]

    @pytest.mark.django_db
    def test_the_replay_queues_the_planned_work_once_the_sweep_has_parked_the_failed_task(self) -> None:
        ticket, _ = _replanned_over_a_failed_coding_task(parked_by=HALT_STAMP)

        Task.objects.replay_orphaned_transitions()

        assert list(ticket.tasks.order_by("pk").values_list("phase", "status")) == [
            FAILED_CODING,
            PLANNED,
            ("coding", Task.Status.PENDING),
        ]
