"""``usage_window_recovery`` — the self-rescheduling re-arm chain.

The crux behavioural contract: a parked usage window is cleared (and its parked tasks
released, the loop pumped, one Slack line posted) at reset or after a routed account
reads healthy.
"""

from datetime import datetime, timedelta
from unittest import mock

import django.test
import pytest
from django.utils import timezone

from teatree.agents.usage_window import park_task_on_all_exhausted
from teatree.core.models import (
    LIMIT_PARKED_PREFIX,
    AnthropicTokenUsage,
    BotPing,
    ConfigSetting,
    Loop,
    Mode,
    ModeOverride,
    Session,
    Task,
    Ticket,
    UsageWindowState,
)
from teatree.core.models.anthropic_token_usage import TokenHealthReading
from teatree.core.models.task_attempt import TaskAttempt
from teatree.credential_health import SourceHealth, set_aside
from teatree.llm.anthropic_limits import LimitCause
from teatree.loops.usage_window_recovery import (
    ensure_usage_window_recovery_chain,
    recover_windows,
    usage_window_recovery,
)
from teatree.task_queues import tasks_setting
from tests.teatree_agents.test_paid_lanes import PaidLaneCase as _PaidLaneCase


class _DownError(RuntimeError):
    """A stand-in dependency failure the best-effort recovery paths must swallow."""


def _raise_down(*_args: object, **_kwargs: object) -> object:
    raise _DownError


def _parked_task(not_before: datetime) -> Task:
    ticket = Ticket.objects.create(issue_url="https://example.com/i/1", role=Ticket.Role.AUTHOR)
    session = Session.objects.create(ticket=ticket)
    task = Task.objects.create(ticket=ticket, session=session, phase="coding")
    Task.objects.filter(pk=task.pk).update(
        status=Task.Status.PENDING,
        not_before=not_before,
    )
    task.refresh_from_db()
    return task


def _due_window() -> UsageWindowState:
    now = timezone.now()
    return UsageWindowState.record_limit(
        lane=TaskAttempt.Lane.SUBSCRIPTION,
        cause=LimitCause.SUBSCRIPTION_SESSION.value,
        resets_at=now - timedelta(minutes=1),
        now=now - timedelta(hours=5),
    )


class TestOperatorPausedTasks(django.test.TestCase):
    def test_an_operator_paused_task_is_not_released_by_window_recovery(self) -> None:
        now = timezone.now()
        task = _parked_task(now + timedelta(days=3650))
        TaskAttempt.objects.create(task=task, error="operator_paused: paused by the operator")
        _due_window()

        recover_windows(now + timedelta(days=4000))

        task.refresh_from_db()
        assert task.status == Task.Status.PENDING
        assert task.not_before is not None
        assert task.not_before > now + timedelta(days=3649)

    def test_a_late_exit_does_not_make_an_operator_pause_a_window_park(self) -> None:
        now = timezone.now()
        task = _parked_task(now)
        TaskAttempt.objects.create(task=task, error="operator_paused: paused by the operator")
        TaskAttempt.objects.create(task=task, exit_code=0, late_interruption=True)
        _due_window()
        recover_windows(now)
        task.refresh_from_db()
        assert task.not_before == now


class TestReArmsOnlyAfterReset(django.test.TestCase):
    """The anti-vacuous contract: no clear/release before the reset, both after it."""

    def test_before_reset_leaves_window_parked(self) -> None:
        now = timezone.now()
        reset = now + timedelta(hours=5)
        UsageWindowState.record_limit(
            lane=TaskAttempt.Lane.SUBSCRIPTION,
            cause=LimitCause.SUBSCRIPTION_SESSION.value,
            resets_at=reset,
            now=now,
        )
        task = _parked_task(not_before=reset)

        outcome = recover_windows(now + timedelta(hours=4, minutes=59))

        assert outcome.cleared == []
        assert UsageWindowState.objects.active_for_lane(TaskAttempt.Lane.SUBSCRIPTION) is not None
        # The task is still parked — not claimable while its not_before is in the future.
        assert Task.objects.claim_next_pending(claimed_by="w") is None
        task.refresh_from_db()
        assert task.not_before == reset

    def test_healthy_routed_account_clears_window_before_reset(self) -> None:
        now = timezone.now()
        reset = now + timedelta(hours=5)
        ConfigSetting.objects.set_value("anthropic_oauth_pass_paths", ["anthropic/recovered/oauth"])
        window = UsageWindowState.record_limit(
            lane=TaskAttempt.Lane.SUBSCRIPTION,
            cause=LimitCause.SUBSCRIPTION_SESSION.value,
            resets_at=reset,
            now=now,
        )
        task = _parked_task(not_before=reset)
        TaskAttempt.objects.create(task=task, error=f"{LIMIT_PARKED_PREFIX}subscription_session: limit reached")
        reading = TokenHealthReading(
            organization_id="org",
            utilization_5h=0.2,
            utilization_7d=0.2,
            status_5h="allowed",
            status_7d="allowed",
            reset_5h=None,
            reset_7d=None,
        )
        with mock.patch("teatree.credential_refresh.AccountProber.read", return_value=reading):
            outcome = recover_windows(now)
        assert outcome.cleared == [window.pk]
        assert outcome.released == 1
        task.refresh_from_db()
        assert task.not_before is None

    def test_a_login_with_no_fresh_reading_is_read_again_while_another_is_spent(self) -> None:
        now = timezone.now()
        ConfigSetting.objects.set_value(
            "anthropic_oauth_pass_paths", ["anthropic/spent/oauth", "anthropic/unread/oauth"]
        )
        AnthropicTokenUsage.objects.record(
            "anthropic/spent/oauth",
            TokenHealthReading(
                organization_id="org-spent",
                utilization_5h=0.1,
                utilization_7d=1.0,
                status_5h="allowed",
                status_7d="rejected",
                reset_5h=None,
                reset_7d=now + timedelta(days=2),
            ),
            now=now,
        )

        with mock.patch("teatree.credential_refresh.AccountProber.read", return_value=None) as read:
            recover_windows(now)

        read.assert_called_once_with("anthropic/unread/oauth")
        assert AnthropicTokenUsage.objects.get(pass_path="anthropic/unread/oauth").unread_since == now

    def test_at_reset_clears_window_and_releases_task(self) -> None:
        now = timezone.now()
        reset = now + timedelta(hours=5)
        window = UsageWindowState.record_limit(
            lane=TaskAttempt.Lane.SUBSCRIPTION,
            cause=LimitCause.SUBSCRIPTION_SESSION.value,
            resets_at=reset,
            now=now,
        )
        task = _parked_task(not_before=reset)

        outcome = recover_windows(reset)

        assert outcome.cleared == [window.pk]
        assert outcome.released == 1
        window.refresh_from_db()
        assert window.cleared_at is not None
        assert UsageWindowState.objects.active_for_lane(TaskAttempt.Lane.SUBSCRIPTION) is None
        task.refresh_from_db()
        assert task.not_before is None  # released — immediately claimable
        assert Task.objects.claim_next_pending(claimed_by="w") is not None

    def test_recovery_posts_one_slack_line(self) -> None:
        now = timezone.now()
        reset = now + timedelta(hours=5)
        UsageWindowState.record_limit(
            lane=TaskAttempt.Lane.SUBSCRIPTION,
            cause=LimitCause.SUBSCRIPTION_SESSION.value,
            resets_at=reset,
            now=now,
        )
        _parked_task(not_before=reset)
        recover_windows(reset)
        assert BotPing.objects.filter(idempotency_key__startswith="usage_window_recovered:").exists()

    def test_a_clear_that_released_nothing_is_silent(self) -> None:
        """No parked task released → no owner DM. The message claims "resumed the loop".

        A window that opens and clears without ever gating work is bookkeeping, not news. The clear still happens and
        is still logged — only the Slack line is withheld.
        """
        now = timezone.now()
        reset = now + timedelta(hours=5)
        window = UsageWindowState.record_limit(
            lane=TaskAttempt.Lane.SUBSCRIPTION,
            cause=LimitCause.SUBSCRIPTION_SESSION.value,
            resets_at=reset,
            now=now,
        )

        outcome = recover_windows(reset)  # no parked task seeded

        assert outcome.cleared == [window.pk], "the window still clears"
        assert outcome.released == 0
        window.refresh_from_db()
        assert window.cleared_at is not None, "clearing is unaffected — only the DM is withheld"
        assert not BotPing.objects.filter(idempotency_key__startswith="usage_window_recovered:").exists()

    def test_all_accounts_exhausted_park_auto_resumes_at_reset(self) -> None:
        # A task parked because every configured account drained must auto-resume at its reset.
        from teatree.agents.usage_window import park_task_on_all_exhausted

        now = timezone.now()
        reset = now + timedelta(hours=2)
        task = _parked_task(not_before=now)  # placeholder; the park below sets the real gate
        Task.objects.filter(pk=task.pk).update(status=Task.Status.CLAIMED, not_before=None)
        task.refresh_from_db()

        parked = park_task_on_all_exhausted(task, resets_at=reset, lane=TaskAttempt.Lane.SUBSCRIPTION, now=now)
        assert parked is not None
        task.refresh_from_db()
        assert task.status == Task.Status.PENDING
        assert task.not_before == reset

        assert recover_windows(now + timedelta(hours=1)).released == 0, "still parked before the reset"
        outcome = recover_windows(reset)
        assert outcome.released == 1
        task.refresh_from_db()
        assert task.not_before is None, "auto-resumed at the reset — claimable again"

    def test_credit_window_is_never_auto_cleared(self) -> None:
        # A null-reset (API-credit) window has no time-based recovery — never cleared here.
        now = timezone.now()
        UsageWindowState.record_limit(
            lane=TaskAttempt.Lane.METERED,
            cause=LimitCause.API_CREDIT.value,
            resets_at=None,
            now=now,
        )
        outcome = recover_windows(now + timedelta(days=30))
        assert outcome.cleared == []
        assert UsageWindowState.objects.active_for_lane(TaskAttempt.Lane.METERED) is not None


class TestAUsablePaidRouteRestoresTheFactory(_PaidLaneCase):
    def setUp(self) -> None:
        super().setUp()
        Mode.objects.get_or_create(name="token-outage", defaults={"entries": {}})
        ConfigSetting.objects.set_value("token_outage_preset_name", "token-outage")
        self.spend_every_login()

    def _park_without_an_api_key(self) -> tuple[Task, datetime]:
        now = timezone.now()
        reset = now + timedelta(hours=3)
        task = self.task()
        Task.objects.filter(pk=task.pk).update(status=Task.Status.CLAIMED)
        task.refresh_from_db()
        with mock.patch.dict("os.environ", {"ANTHROPIC_API_KEY": ""}):
            park_task_on_all_exhausted(task, resets_at=reset, lane=TaskAttempt.Lane.SUBSCRIPTION, now=now)
        assert ModeOverride.objects.current() is not None
        task.refresh_from_db()
        assert task.not_before == reset
        return task, now

    def test_a_key_that_becomes_usable_releases_quota_parks_and_the_automatic_mode(self) -> None:
        task, now = self._park_without_an_api_key()

        recovered = recover_windows(now)

        task.refresh_from_db()
        assert recovered.released == 1
        assert task.not_before is None
        assert ModeOverride.objects.current() is None
        assert UsageWindowState.objects.active_for_lane(TaskAttempt.Lane.SUBSCRIPTION) is not None

    def test_a_manual_mode_remains_while_the_quota_park_is_released(self) -> None:
        task, now = self._park_without_an_api_key()
        ModeOverride.objects.set_override("token-outage", reason="operator hold")

        recover_windows(now)

        task.refresh_from_db()
        assert task.not_before is None
        assert ModeOverride.objects.current().reason == "operator hold"

    def test_an_unavailable_key_keeps_the_quota_park_and_automatic_mode(self) -> None:
        task, now = self._park_without_an_api_key()

        with mock.patch.dict("os.environ", {"ANTHROPIC_API_KEY": ""}):
            assert recover_windows(now).released == 0

        task.refresh_from_db()
        assert task.not_before > now
        assert ModeOverride.objects.current() is not None

    def test_an_explicit_plans_only_retry_never_moves_to_the_paid_route(self) -> None:
        task, now = self._park_without_an_api_key()
        Task.objects.filter(pk=task.pk).update(execution_reason="[plans-only-retry]")

        assert recover_windows(now).released == 0

        task.refresh_from_db()
        assert task.not_before > now

    def test_a_stale_automatic_mode_is_cleared_even_without_a_remaining_quota_park(self) -> None:
        task, now = self._park_without_an_api_key()
        Task.objects.filter(pk=task.pk).update(not_before=None)

        recover_windows(now)

        assert ModeOverride.objects.current() is None

    def test_pure_authentication_failure_does_not_spend_the_api_key(self) -> None:
        task, now = self._park_without_an_api_key()
        for path in ("anthropic/first/oauth", "anthropic/second/oauth"):
            set_aside(path, SourceHealth.INVALID, now=now, value="revoked")
        recover_windows(now)
        task.refresh_from_db()
        assert task.not_before is not None
        assert ModeOverride.objects.current() is not None


class TestTaskBody(django.test.TestCase):
    def test_task_body_recovers_a_due_window(self) -> None:
        now = timezone.now()
        window = UsageWindowState.record_limit(
            lane=TaskAttempt.Lane.SUBSCRIPTION,
            cause=LimitCause.SUBSCRIPTION_SESSION.value,
            resets_at=now - timedelta(minutes=1),  # already due
            now=now - timedelta(hours=5),
        )
        result = usage_window_recovery.func()
        assert result.get("cleared") == 1
        window.refresh_from_db()
        assert window.cleared_at is not None


# The suite's default TASKS backend does not persist enqueues; the real DatabaseBackend
# (mirroring test_timer_reconciler's `_DB_TASKS`) is required to assert a queued successor.
_DB_TASKS = tasks_setting()


@django.test.override_settings(USE_TZ=True, TASKS=_DB_TASKS)
class TestChainScheduling(django.test.TestCase):
    """The self-rescheduling enqueue plumbing — asserts post-``enqueue()`` READY rows."""

    def setUp(self) -> None:
        from django_tasks_db.models import DBTaskResult

        DBTaskResult.objects.all().delete()

    def test_ensure_chain_seeds_one_pending_and_is_idempotent(self) -> None:
        ensure_usage_window_recovery_chain()
        ensure_usage_window_recovery_chain()
        from django.tasks import TaskResultStatus
        from django_tasks_db.models import DBTaskResult

        pending = DBTaskResult.objects.filter(
            task_path=usage_window_recovery.module_path, status=TaskResultStatus.READY
        )
        assert pending.count() == 1

    def test_self_dedups_when_a_recovery_is_already_pending(self) -> None:
        ensure_usage_window_recovery_chain()  # one pending recovery already carries the chain
        assert usage_window_recovery.func() == {"deduped": 1}

    def test_reschedules_itself_after_a_pass(self) -> None:
        usage_window_recovery.func()
        from django.tasks import TaskResultStatus
        from django_tasks_db.models import DBTaskResult

        assert DBTaskResult.objects.filter(
            task_path=usage_window_recovery.module_path, status=TaskResultStatus.READY
        ).exists()

    def test_a_recovery_body_that_raises_still_leaves_a_queued_successor(self) -> None:
        # Successor-FIRST, like every other loop chain: this is the ONLY thing that
        # re-arms a parked window, so a raise inside the body ending the chain leaves
        # every parked task parked with nothing left to release it.
        from django.tasks import TaskResultStatus
        from django_tasks_db.models import DBTaskResult

        with (
            mock.patch("teatree.loops.usage_window_recovery.recover_windows", side_effect=_DownError),
            pytest.raises(_DownError),
        ):
            usage_window_recovery.func()

        assert DBTaskResult.objects.filter(
            task_path=usage_window_recovery.module_path, status=TaskResultStatus.READY
        ).exists()


class TestSideEffectsAreBestEffort(django.test.TestCase):
    def test_pump_refines_the_registered_loop_timers(self) -> None:
        calls: list[str] = []

        def _record(name: str, *, run_after: object) -> None:
            calls.append(name)

        with (
            mock.patch("teatree.loops.chain_membership.timer_chain_loop_names", return_value={"dispatch"}),
            mock.patch("teatree.loops.timer_chains.refine_successor", _record),
        ):
            _due_window()
            recover_windows(timezone.now())
        assert calls == ["dispatch"]

    def test_pump_leaves_a_loop_inside_its_cadence_unwoken_and_not_due(self) -> None:
        now = timezone.now()
        loop, _ = Loop.objects.update_or_create(
            name="inbox",
            defaults={
                "script": "src/teatree/loops/inbox/loop.py",
                "delay_seconds": 900,
                "enabled": True,
                "last_run_at": now - timedelta(minutes=2),
                "woken_at": None,
            },
        )
        _due_window()

        with mock.patch("teatree.loops.chain_membership.timer_chain_loop_names", return_value={"inbox"}):
            recover_windows(now)

        loop.refresh_from_db()
        assert loop.woken_at is None
        assert not loop.is_due(now)

    def test_notify_failure_never_breaks_recovery(self) -> None:
        window = _due_window()
        with mock.patch("teatree.core.notify.notify_user", _raise_down):
            outcome = recover_windows(timezone.now())
        assert outcome.cleared == [window.pk]  # cleared despite the notify blowing up

    def test_pump_failure_never_breaks_recovery(self) -> None:
        window = _due_window()
        with mock.patch("teatree.loops.chain_membership.timer_chain_loop_names", _raise_down):
            outcome = recover_windows(timezone.now())
        assert outcome.cleared == [window.pk]  # cleared despite the loop pump blowing up
