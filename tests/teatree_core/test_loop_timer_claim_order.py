import datetime as dt
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.tasks import TaskResultStatus
from django.test import override_settings
from django_tasks_db.models import DBTaskResult

from teatree.core.models import Loop
from teatree.loops import timer_chains
from teatree.task_queues import tasks_setting

NOW = dt.datetime(2026, 10, 30, 15, 0, 58, tzinfo=dt.UTC)
OLDER_ID = "2fb09482ce844a4ba626d00485af1c47"
NEWER_ID = "243f4fedd2bf43c181b388bea96e412e"
EARLIER_CLAIM = dt.timedelta(seconds=200)
DB_TASKS = tasks_setting()


class TestLoopTimerClaimOrder:
    @pytest.mark.django_db
    @pytest.mark.parametrize(
        ("other_started", "my_started", "other_id", "my_id", "expected"),
        [
            (NOW - EARLIER_CLAIM, NOW, OLDER_ID, NEWER_ID, "deduped"),
            (NOW, NOW - EARLIER_CLAIM, NEWER_ID, OLDER_ID, "ticked"),
            (NOW, NOW, NEWER_ID, OLDER_ID, "deduped"),
            (NOW, NOW, OLDER_ID, NEWER_ID, "ticked"),
            (None, NOW - EARLIER_CLAIM, NEWER_ID, OLDER_ID, "deduped"),
            (NOW - EARLIER_CLAIM, None, OLDER_ID, NEWER_ID, "ticked"),
            (NOW, "absent", NEWER_ID, OLDER_ID, "deduped"),
            (NOW - EARLIER_CLAIM, "absent", OLDER_ID, NEWER_ID, "ticked"),
            (NOW - dt.timedelta(seconds=1200), NOW, NEWER_ID, OLDER_ID, "ticked"),
        ],
        ids=[
            "incident",
            "older-fire",
            "tie-loses",
            "tie-wins",
            "other-unclaimed",
            "self-unclaimed",
            "self-absent-loses",
            "self-absent-wins",
            "corpse",
        ],
    )
    def test_claim_order_through_timer_body(
        self,
        other_started: dt.datetime | None,
        my_started: dt.datetime | str | None,
        other_id: str,
        my_id: str,
        expected: str,
    ) -> None:
        Loop.objects.all().delete()
        Loop.objects.create(
            name="resource_pressure",
            script="src/teatree/loops/resource_pressure/loop.py",
            delay_seconds=300,
            enabled=True,
        )
        with override_settings(TASKS=DB_TASKS), patch("django.utils.timezone.now", return_value=NOW):
            for row_id, started_at in ((other_id, other_started), (my_id, my_started)):
                if started_at == "absent":
                    continue
                timer_chains.loop_timer.enqueue("resource_pressure")
                row = timer_chains.pending_loop_timers("resource_pressure")[0]
                DBTaskResult.objects.filter(pk=row.pk).update(
                    id=row_id, status=TaskResultStatus.RUNNING, started_at=started_at
                )
            context = SimpleNamespace(task_result=SimpleNamespace(id=my_id))
            with patch.object(
                timer_chains, "run_deadlined_tick", return_value={"timed_out": False, "returncode": 0}
            ) as tick:
                result = timer_chains.loop_timer.func(context, "resource_pressure")

            assert result["action"] == expected
            assert tick.call_count == (1 if expected == "ticked" else 0)
            assert len(timer_chains.pending_loop_timers("resource_pressure")) == 1
