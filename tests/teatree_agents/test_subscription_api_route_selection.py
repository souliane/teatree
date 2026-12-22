"""Subscription and owned API routes keep their order when the removed cloud lane is absent."""

import datetime as dt
import os
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.agents.harness_build_context import HarnessBuildContext
from teatree.agents.harness_dispatch import _skill_route_selection
from teatree.agents.harness_registry import NoAvailableHarnessError
from teatree.agents.skill_routing import clear_route_availability_cache
from teatree.config import AgentHarnessProvider, UserSettings
from teatree.core.models import TaskAttempt, UsageWindowState
from tests._control_plane import CONTROL_PLANE
from tests._routed_dispatch_kit import use_config_db

ROUTE = {
    "code": [
        {"harness": "claude_sdk", "model": "claude-opus-5-5"},
    ]
}


class TestTheRouterWhenThePlansAreSpent(TestCase):
    def setUp(self) -> None:
        clear_route_availability_cache()
        self.addCleanup(clear_route_availability_cache)
        self.enterContext(patch.dict(os.environ, CONTROL_PLANE))
        use_config_db(self, ROUTE)

    def select(self, *, paid_routes: bool = True, phase: str = "coding", skill: str = "code"):
        settings = UserSettings(
            agent_harness_provider=AgentHarnessProvider.SUBSCRIPTION_OAUTH,
            agent_route_order=["subscription", "api_key"] if paid_routes else ["subscription"],
        )
        context = HarnessBuildContext(phase=phase, settings=settings, overlay="t3-teatree")
        return _skill_route_selection(context, skills=[skill], phase_candidates=[])

    def spend_the_plans(self) -> None:
        now = dt.datetime.now(dt.UTC)
        UsageWindowState.record_limit(
            lane=TaskAttempt.Lane.SUBSCRIPTION,
            cause="subscription_weekly",
            resets_at=now + dt.timedelta(days=2),
            now=now,
        )

    def test_with_the_plans_available_the_first_candidate_runs(self) -> None:
        route = self.select()

        assert route is not None
        assert route.candidate.harness == "claude_sdk"
        assert not route.has_later_candidate

    def test_with_the_plans_spent_and_no_usable_api_key_the_task_waits(self) -> None:
        self.spend_the_plans()

        with pytest.raises(NoAvailableHarnessError) as raised:
            self.select()

        by_name = {rejection.name: rejection for rejection in raised.value.rejected}
        assert set(by_name) == {"claude_sdk"}
        assert by_name["claude_sdk"].retry_at is not None

    def test_with_the_plans_spent_and_a_usable_api_key_the_paid_order_takes_the_key(self) -> None:
        self.spend_the_plans()
        self.enterContext(patch.dict(os.environ, {"ANTHROPIC_API_KEY": "synthetic-api-key"}))

        route = self.select()

        assert route is not None
        assert (route.candidate.harness, route.provider) == ("claude_sdk", AgentHarnessProvider.API_KEY)
        assert not route.has_later_candidate

    def test_with_no_paid_route_listed_a_usable_api_key_is_left_unused_and_the_task_parks_on_the_plans_window(
        self,
    ) -> None:
        self.spend_the_plans()
        self.enterContext(patch.dict(os.environ, {"ANTHROPIC_API_KEY": "synthetic-api-key"}))

        with pytest.raises(NoAvailableHarnessError) as raised:
            self.select(paid_routes=False)

        assert {rejection.name: rejection.retry_at is not None for rejection in raised.value.rejected} == {
            "claude_sdk": True,
        }

    def test_a_verification_phase_pinned_in_code_to_claude_sdk_takes_the_api_key_too(self) -> None:
        use_config_db(self, {"review": ROUTE["code"]})
        self.spend_the_plans()
        self.enterContext(patch.dict(os.environ, {"ANTHROPIC_API_KEY": "synthetic-api-key"}))

        route = self.select(phase="reviewing", skill="review")

        assert route is not None
        assert (route.candidate.harness, route.provider) == ("claude_sdk", AgentHarnessProvider.API_KEY)
