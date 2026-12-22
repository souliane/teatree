import datetime as dt
from collections.abc import Callable
from unittest.mock import MagicMock, patch

import pytest
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from teatree.config import get_effective_settings
from teatree.core import agent_admission as gate_mod
from teatree.core import task_dispatch as task_dispatch_mod
from teatree.core.admission.measured_admission import Decision
from teatree.core.admission_governor import QuotaSignal
from teatree.core.agent_admission import AgentAdmission, agent_admission_verdict
from teatree.core.modelkit.phases import PhaseCost
from teatree.core.models import ConfigSetting, ModeOverride, Session, Task, TaskAttempt, Ticket, UsageWindowState
from teatree.core.tasks import execute_task
from tests.teatree_core.conftest import IMMEDIATE_BACKEND

pytestmark = pytest.mark.django_db


_WEEK = 7 * 24 * 3600


def _healthy_quota() -> QuotaSignal:
    return QuotaSignal(
        fresh=True,
        all_accounts_exhausted=False,
        weekly_utilization=0.1,
        short_utilization=0.1,
        seconds_to_weekly_reset=_WEEK * 0.5,
    )


def _exhausted_quota() -> QuotaSignal:
    return QuotaSignal(
        fresh=True,
        all_accounts_exhausted=True,
        weekly_utilization=1.0,
        short_utilization=1.0,
        seconds_to_weekly_reset=100.0,
    )


def _denied(reason: str) -> AgentAdmission:
    return AgentAdmission(expensive_denied=reason, cheap_denied=reason, review_denied=reason, retiring_denied=reason)


def _admitted() -> AgentAdmission:
    return AgentAdmission(expensive_denied=None, cheap_denied=None, review_denied=None, retiring_denied=None)


_CEILING_PARTS = (
    "ceiling",
    "cores",
    "per_core",
    "machine_ceiling",
    "weekly_pace",
    "expensive_lane",
    "cheap_lane",
    "review_lane",
    "retiring_lane",
    "expensive_occupied",
    "cheap_occupied",
    "review_occupied",
    "retiring_occupied",
    "architectural_review_lane",
    "architectural_review_occupied",
    "architectural_review_denied",
    "maintenance_lane",
    "maintenance_occupied",
    "maintenance_denied",
    "answering_lane",
    "answering_occupied",
    "answering_denied",
)


class TestDrainConsultsTheGovernor(TestCase):
    def setUp(self) -> None:
        from django.db.models.signals import post_save

        from teatree.core.signals import _auto_enqueue_task

        post_save.disconnect(_auto_enqueue_task, sender=Task, dispatch_uid="auto_enqueue_task")
        self.addCleanup(post_save.connect, _auto_enqueue_task, sender=Task, dispatch_uid="auto_enqueue_task")

    def _pending_headless(self) -> Task:
        ticket = Ticket.objects.create()
        session = Session.objects.create(ticket=ticket)
        return Task.objects.create(
            ticket=ticket,
            session=session,
            status=Task.Status.PENDING,
            phase="coding",
        )

    @override_settings(**IMMEDIATE_BACKEND)
    def test_drain_admits_nothing_on_a_governor_deny(self) -> None:
        from teatree.core.tasks import drain_queue_body

        task = self._pending_headless()
        with patch.object(gate_mod, "agent_admission_verdict", return_value=_denied("weekly window spent")):
            result = drain_queue_body()

        assert result["enqueued"] == []
        task.refresh_from_db()
        assert task.status == Task.Status.PENDING

    @override_settings(**IMMEDIATE_BACKEND)
    def test_drain_admits_when_the_governor_is_silent(self) -> None:
        from teatree.core.tasks import drain_queue_body

        task = self._pending_headless()
        with (
            patch.object(gate_mod, "agent_admission_verdict", return_value=_admitted()),
            patch.object(task_dispatch_mod, "execute_task") as enqueue_task,
        ):
            enqueue_task.enqueue = MagicMock()
            result = drain_queue_body()

        assert task.pk in result["enqueued"]


class TestAutoEnqueueConsultsTheGovernor(TestCase):
    @override_settings(**IMMEDIATE_BACKEND)
    def test_immediate_backend_accepts_the_shipped_cheap_queue(self) -> None:
        assert execute_task.using(queue_name="cheap").queue_name == "cheap"

    @override_settings(**IMMEDIATE_BACKEND)
    def test_auto_enqueue_is_suppressed_on_a_governor_deny(self) -> None:
        # The post_save auto-enqueue must consult the governor: a DENY leaves the
        # task PENDING for the (also-gated) drain, never fires the dispatch.
        ticket = Ticket.objects.create()
        session = Session.objects.create(ticket=ticket)
        with (
            patch.object(gate_mod, "agent_admission_verdict", return_value=_denied("load over watermark")),
            patch.object(task_dispatch_mod, "execute_task") as enqueue_task,
        ):
            enqueue_task.enqueue = MagicMock()
            Task.objects.create(
                ticket=ticket,
                session=session,
                status=Task.Status.PENDING,
                phase="coding",
            )
            enqueue_task.enqueue.assert_not_called()


class TestTheClaimAdmissionGateDeniesBothClasses(TestCase):
    def test_the_off_posture_denies_even_with_the_governor_live(self) -> None:
        ModeOverride.objects.set_override("off", reason="test: the operator stopped the fleet")

        verdict = agent_admission_verdict()

        assert "admits no loop" in (verdict.denied_for(PhaseCost.EXPENSIVE) or "")
        assert "admits no loop" in (verdict.denied_for(PhaseCost.CHEAP) or "")


def _pin_metered_harness() -> None:
    """The operator's own metered pin — the harness must move before the provider validates."""
    ConfigSetting.objects.set_value("agent_harness", "pydantic_ai")
    ConfigSetting.objects.set_value("agent_harness_provider", "openai_compatible")


def _exhausted_fleet() -> None:
    """Every configured Anthropic account drained — the fleet the metered lane never touches."""
    from teatree.core.models.anthropic_token_usage import AnthropicTokenUsage

    accounts = [f"anthropic/account-{index}" for index in range(2)]
    ConfigSetting.objects.set_value("anthropic_oauth_pass_paths", accounts)
    for account in accounts:
        AnthropicTokenUsage.objects.create(
            pass_path=account,
            utilization_5h=1.0,
            utilization_7d=1.0,
            status_7d="rejected",
            reset_7d=timezone.now() + dt.timedelta(days=3),
            checked_at=timezone.now(),
            valid_until=timezone.now() + dt.timedelta(days=3),
        )


class TestAdmissionIsLaneAware(TestCase):
    """A dispatch is judged against the budget it would actually spend.

    ``BRAKE_PRECEDENCE`` leads with ``accounts-exhausted``, so an exhausted OAuth fleet
    HALTed every dispatch — including the metered ones that authenticate through a key
    the fleet says nothing about. That is the 307 refused tasks the ticket names.
    """

    def _park_the_metered_lane(self) -> None:
        UsageWindowState.record_limit(
            lane=TaskAttempt.Lane.METERED,
            cause="rate_limit",
            resets_at=timezone.now() + dt.timedelta(hours=1),
        )

    def test_control_a_subscription_exhausted_fleet_does_not_block_a_metered_dispatch(self) -> None:
        _pin_metered_harness()
        _exhausted_fleet()

        with patch.object(gate_mod, "read_capacity", return_value=Decision(20, "headroom", 20, hold=False, inputs={})):
            verdict = agent_admission_verdict()

        assert verdict.expensive_denied is None

    def test_metered_park_halts_the_review_lane_too(self) -> None:
        _pin_metered_harness()
        self._park_the_metered_lane()

        with patch.object(gate_mod, "read_capacity", return_value=Decision(20, "headroom", 20, hold=False, inputs={})):
            verdict = agent_admission_verdict()

        assert "metered lane is parked" in (verdict.denied_for(PhaseCost.EXPENSIVE) or "")
        assert "metered lane is parked" in (verdict.denied_for(PhaseCost.CHEAP) or "")

    def test_control_a_healthy_anthropic_fleet_does_not_rescue_a_parked_metered_lane(self) -> None:
        _pin_metered_harness()
        from teatree.core.models.anthropic_token_usage import AnthropicTokenUsage

        AnthropicTokenUsage.objects.create(
            pass_path="anthropic/healthy",
            utilization_5h=0.01,
            utilization_7d=0.01,
            checked_at=timezone.now(),
            valid_until=timezone.now() + dt.timedelta(minutes=10),
        )
        self._park_the_metered_lane()

        with patch.object(gate_mod, "read_capacity", return_value=Decision(20, "headroom", 20, hold=False, inputs={})):
            verdict = agent_admission_verdict()

        assert verdict.expensive_denied is not None
        assert "metered" in verdict.expensive_denied

    def test_control_the_subscription_lane_is_still_judged_on_the_fleet(self) -> None:
        ConfigSetting.objects.set_value("agent_harness", "claude_sdk")
        ConfigSetting.objects.set_value("agent_harness_provider", "subscription_oauth")
        ConfigSetting.objects.set_value("agent_route_order", ["subscription"])
        _exhausted_fleet()
        self._park_the_metered_lane()

        with patch.object(gate_mod, "read_capacity", return_value=Decision(20, "headroom", 20, hold=False, inputs={})):
            verdict = agent_admission_verdict()

        assert verdict.expensive_denied is not None
        assert "quota-exhausted" in verdict.expensive_denied, "a metered park must not govern a subscription dispatch"


class TestAMeteredParkAdmitsZeroTasks(TestCase):
    """The 307-dispatch shape: a refused lane must enqueue NOTHING, not fail each row."""

    def setUp(self) -> None:
        from django.db.models.signals import post_save

        from teatree.core.signals import _auto_enqueue_task

        post_save.disconnect(_auto_enqueue_task, sender=Task, dispatch_uid="auto_enqueue_task")
        self.addCleanup(post_save.connect, _auto_enqueue_task, sender=Task, dispatch_uid="auto_enqueue_task")
        _pin_metered_harness()

    def _pending(self, count: int) -> list[Task]:
        tickets = [Ticket.objects.create() for _ in range(count)]
        return [
            Task.objects.create(
                ticket=ticket, session=Session.objects.create(ticket=ticket), status=Task.Status.PENDING, phase="coding"
            )
            for ticket in tickets
        ]

    def _park_the_metered_lane(self) -> None:
        UsageWindowState.record_limit(
            lane=TaskAttempt.Lane.METERED,
            cause="rate_limit",
            resets_at=timezone.now() + dt.timedelta(hours=1),
        )

    @override_settings(**IMMEDIATE_BACKEND)
    def test_a_parked_lane_enqueues_zero_and_leaves_every_row_pending(self) -> None:
        from teatree.core.tasks import drain_queue_body

        pending = self._pending(5)
        self._park_the_metered_lane()

        with (
            patch.object(gate_mod, "read_capacity", return_value=Decision(20, "headroom", 20, hold=False, inputs={})),
            patch.object(task_dispatch_mod, "execute_task") as enqueue_task,
        ):
            enqueue_task.enqueue = MagicMock()
            result = drain_queue_body()

        assert result["enqueued"] == []
        assert enqueue_task.enqueue.call_count == 0
        for task in pending:
            task.refresh_from_db()
            assert task.status == Task.Status.PENDING

    @override_settings(**IMMEDIATE_BACKEND)
    def test_control_an_unparked_lane_still_drains(self) -> None:
        from teatree.core.tasks import drain_queue_body

        pending = self._pending(2)

        with (
            patch.object(gate_mod, "read_capacity", return_value=Decision(20, "headroom", 20, hold=False, inputs={})),
            patch.object(task_dispatch_mod, "execute_task") as enqueue_task,
        ):
            enqueue_task.enqueue = MagicMock()
            result = drain_queue_body()

        assert set(result["enqueued"]) == {task.pk for task in pending}


class TestOneVerdictResolvesTheSettingsOnce(TestCase):
    """Every Task creation runs a verdict, so each extra resolution is paid per row."""

    def _config_reads(self, probe: Callable[[], object]) -> int:
        table = ConfigSetting._meta.db_table
        with CaptureQueriesContext(connection) as captured:
            probe()
        return sum(table in query["sql"] for query in captured.captured_queries)

    def _assert_one_resolution(self) -> None:
        one = self._config_reads(get_effective_settings)
        assert one > 0, "control: a resolution must be observable as config-table reads"
        # The fleet-admission block reads the preset rows directly, ahead of the governor's resolution.
        with (
            patch.object(gate_mod, "claim_admission_block_reason", return_value=None),
            patch.object(gate_mod, "read_capacity", return_value=Decision(20, "headroom", 20, hold=False, inputs={})),
        ):
            assert self._config_reads(agent_admission_verdict) == one

    def test_the_subscription_lane_resolves_once(self) -> None:
        ConfigSetting.objects.set_value("agent_harness_provider", "subscription_oauth")
        self._assert_one_resolution()

    def test_the_metered_lane_resolves_once(self) -> None:
        _pin_metered_harness()
        self._assert_one_resolution()
