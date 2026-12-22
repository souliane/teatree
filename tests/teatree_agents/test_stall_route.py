"""The stall preview reads route holds without recording any, and an unread hold is reported as unread."""

from dataclasses import replace
from datetime import datetime, timedelta
from unittest.mock import patch

from django.db import OperationalError
from django.test import TestCase
from django.utils import timezone

from teatree.agents import harness_registry
from teatree.agents.harness_dispatch import resolve_dispatch_harness
from teatree.agents.skill_routing import QUOTA_AUTH_HOLD
from teatree.agents.stall_route import alternative
from teatree.core.modelkit.phases import normalize_phase
from teatree.core.models import (
    AgentAccountRouteAvailability,
    AgentRouteAvailability,
    Session,
    Task,
    TaskAttempt,
    Ticket,
)
from teatree.core.repair_loop import RecoveryRoute
from teatree.utils.secrets import INSTANCE_ACCOUNT_OWNER
from tests._control_store import bound_control_store
from tests.teatree_agents._route_fakes import register_stub_harnesses

_PHASE = "testing"
_ROUTES = [{"harness": "harness-one", "model": "model-one"}, {"harness": "harness-two", "model": "model-two"}]


class TestTheStallPreview(TestCase):
    def setUp(self) -> None:
        register_stub_harnesses(self, "harness-one", "harness-two")
        self.store = bound_control_store(self)
        self.store.set_setting("agent_stage_models", {_PHASE: {"harness": "inherit"}})
        self.store.set_setting("agent_skill_models", {"test": _ROUTES})
        self.ticket = Ticket.objects.create()
        self.task = Task.objects.create(
            ticket=self.ticket, session=Session.objects.create(ticket=self.ticket), phase=_PHASE
        )
        for _ in range(2):
            attempt = TaskAttempt.objects.create(
                task=self.task, ended_at=timezone.now(), exit_code=1, error="the rollout table is missing"
            )
            TaskAttempt.objects.filter(pk=attempt.pk).update(
                route_source_skill="test",
                selected_harness="harness-one",
                selected_model="model-one",
                error_fingerprint="same-failure",
            )

    def _hold(self, *, owner: str, observed_at: datetime, retry_at: datetime) -> None:
        store = AgentAccountRouteAvailability if owner else AgentRouteAvailability
        store.objects.create(
            overlay=self.ticket.overlay or "",
            harness="harness-two",
            model="model-two",
            phase=normalize_phase(_PHASE),
            **({"account_owner": owner} if owner else {}),
            unavailable_reason="api_error_status=429",
            observed_at=observed_at,
            retry_at=retry_at,
        )

    def _preview(self) -> RecoveryRoute:
        return alternative(self.ticket, _PHASE, self.task, list(self.task.attempts.order_by("pk")))

    def test_a_hold_it_cannot_read_is_reported_unread_rather_than_offering_the_route(self) -> None:
        now = timezone.now()
        self._hold(owner=INSTANCE_ACCOUNT_OWNER, observed_at=now, retry_at=now + QUOTA_AUTH_HOLD)

        with patch.object(
            AgentAccountRouteAvailability.objects, "filter", side_effect=OperationalError("read refused")
        ):
            route = self._preview()

        assert route.candidate is None
        assert "unreadable" in route.unread

    def test_a_healthy_probe_over_an_expired_hold_leaves_the_hold_row_alone(self) -> None:
        now = timezone.now()
        self._hold(owner="", observed_at=now - timedelta(hours=2), retry_at=now - timedelta(hours=1))

        route = self._preview()

        assert route.candidate == ("harness-two", "model-two")
        assert AgentRouteAvailability.objects.filter(harness="harness-two").count() == 1

    def _alias_the_second_model(self) -> None:
        spec = harness_registry.resolve_harness_spec("harness-two")
        aliases = {"model-two": "vendor/model-two", "legacy-model-two": "vendor/model-two"}
        alias_backend = replace(spec, concrete_model=lambda context: aliases.get(context.model, context.model))
        self.enterContext(patch.dict(harness_registry._REGISTRY, {"harness-two": alias_backend}))

    def test_a_skill_route_with_an_alias_for_the_failed_model_is_skipped(self) -> None:
        self._alias_the_second_model()
        self.store.set_setting("agent_skill_models", {"test": list(reversed(_ROUTES))})
        self.task.attempts.update(selected_harness="harness-two", selected_model="vendor/model-two")

        assert self._preview().candidate == ("harness-one", "model-one")

    def test_a_previously_recorded_alias_also_counts_as_a_failed_model(self) -> None:
        self._alias_the_second_model()
        self.store.set_setting("agent_skill_models", {"test": list(reversed(_ROUTES))})
        self.task.attempts.update(selected_harness="harness-two", selected_model="legacy-model-two")

        assert self._preview().candidate == ("harness-one", "model-one")

    def test_a_skill_route_displays_the_model_it_will_run_and_keeps_the_configured_request(self) -> None:
        self._alias_the_second_model()
        self.store.set_setting("agent_skill_models", {"test": _ROUTES[1:]})

        route = self._preview()
        dispatch = resolve_dispatch_harness(self.task, phase=_PHASE, skills=["test"])

        assert route.candidate == ("harness-two", "vendor/model-two")
        assert dispatch.model == "model-two"
        assert dispatch.recorded_model == "vendor/model-two"
