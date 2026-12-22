"""A refused teardown is one standing health row with its reason and next retry, gone once the checkout is."""

from datetime import timedelta

from django.tasks import TaskResultStatus
from django.test import TestCase, override_settings
from django.utils import timezone
from django_tasks_db.models import DBTaskResult

from teatree.core.factory.health_signal import HealthSignal
from teatree.core.factory.operational_health import collect_signals
from teatree.core.models import Ticket, Worktree
from teatree.core.tasks import TeardownDispatch
from teatree.task_queues import tasks_setting

REFUSAL = "refused teardown — 2 commit(s) on NO remote (data loss): abc1234, def5678"


def _refused() -> list[HealthSignal]:
    return [signal for signal in collect_signals().signals if signal.kind == "refused_teardown"]


@override_settings(TASKS=tasks_setting())
class RefusedTeardownTests(TestCase):
    def _merged_ticket_holding_a_checkout(self) -> Ticket:
        ticket = Ticket.objects.create(overlay="test", short_description="Round the totals")
        ticket.state = Ticket.State.MERGED
        ticket.save(update_fields=["state"])
        Worktree.objects.create(
            ticket=ticket, overlay="test", repo_path="r", branch="b", extra={"worktree_path": "/tmp/wt"}
        )
        return ticket

    def _teardown_ran(self, ticket: Ticket, *, ok: bool, ago: timedelta) -> None:
        TeardownDispatch.enqueue_once(ticket.pk, fsm_terminal=False)
        rows = DBTaskResult.objects.filter(
            task_path=TeardownDispatch.TASK_PATH, args_kwargs__args=[ticket.pk], status=TaskResultStatus.READY
        )
        at = timezone.now() - ago
        detail = "removed 1 worktree" if ok else REFUSAL
        rows.update(
            status=TaskResultStatus.SUCCESSFUL,
            started_at=at,
            finished_at=at,
            return_value={"ticket_id": ticket.pk, "ok": ok, "detail": detail},
        )

    def test_a_refusal_is_one_row_naming_the_reason_and_the_next_try(self) -> None:
        ticket = self._merged_ticket_holding_a_checkout()
        self._teardown_ran(ticket, ok=False, ago=timedelta(hours=7))
        self._teardown_ran(ticket, ok=False, ago=timedelta(minutes=5))

        (signal,) = _refused()

        retry = DBTaskResult.objects.order_by("-finished_at").first().finished_at + TeardownDispatch.RETRY_COOLDOWN
        assert signal.fingerprint == f"refused-teardown:{ticket.pk}"
        assert REFUSAL in signal.summary
        assert "Round the totals" in signal.summary
        assert f"next try after {retry:%Y-%m-%d %H:%M} UTC" in signal.summary

    def test_a_later_teardown_that_went_through_clears_the_row(self) -> None:
        ticket = self._merged_ticket_holding_a_checkout()
        self._teardown_ran(ticket, ok=False, ago=timedelta(hours=7))
        self._teardown_ran(ticket, ok=True, ago=timedelta(minutes=5))

        assert _refused() == []

    def test_the_row_goes_once_the_checkout_is_gone(self) -> None:
        ticket = self._merged_ticket_holding_a_checkout()
        self._teardown_ran(ticket, ok=False, ago=timedelta(minutes=5))
        assert len(_refused()) == 1

        ticket.worktrees.all().delete()

        assert _refused() == []
