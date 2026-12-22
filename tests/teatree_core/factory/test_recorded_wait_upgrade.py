import datetime as dt

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from django.utils import timezone

from teatree.core.factory.phase_task_mint import create_phase_task
from teatree.core.models import Task, Ticket
from teatree.core.models.errors import InvalidTransitionError
from tests.teatree_core._self_review_helpers import author_ticket


class TestRecordedWaitUpgrade(TransactionTestCase):
    def test_upgrade_preserves_legacy_waits_and_ignores_invalid_deadlines(self) -> None:
        held = author_ticket(issue_url="https://github.com/example/project/issues/1")
        malformed = author_ticket(issue_url="https://github.com/example/project/issues/2")
        waiting_task = create_phase_task(held, phase="reviewing", agent_id="review", reason="check the work")
        ready_task = create_phase_task(malformed, phase="reviewing", agent_id="review", reason="check the work")
        offset = dt.timezone(dt.timedelta(hours=20, minutes=30, seconds=15))
        until = (timezone.now().replace(microsecond=0) + dt.timedelta(hours=1)).astimezone(offset)
        wait = {"reason": "waiting for a reply", "until": until.strftime("%Y%m%dT%H%M%S%z")}
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        before_deadline = [("core", "0014_bot_ping_refused")]
        try:
            historical = executor.migrate(before_deadline).apps.get_model("core", "Ticket")
            historical.objects.filter(pk=held.pk).update(extra={**held.extra, "recorded_wait": wait})
            historical.objects.filter(pk=malformed.pk).update(
                extra={**malformed.extra, "recorded_wait": {**wait, "until": "2050-02-31T12:00:00+00:00"}}
            )
        finally:
            MigrationExecutor(connection).migrate(latest)

        held.refresh_from_db()
        assert held.wait_until() == until
        assert held.active_wait() == wait
        assert not Task.objects.filter(pk=waiting_task.pk).claimable().exists()
        with pytest.raises(InvalidTransitionError, match="waits until"):
            waiting_task.claim(claimed_by="worker")
        assert Ticket.objects.get(pk=malformed.pk).wait_until() is None
        assert Task.objects.filter(pk=ready_task.pk).claimable().exists()
