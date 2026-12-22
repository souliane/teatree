"""A spent subscription window engages the token-outage preset only when no other lane can take the work."""

from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

import teatree.agents.harness_dispatch as harness_dispatch_mod
from teatree.agents.harness_registry import HarnessCapabilities
from teatree.agents.usage_window import park_task_on_limit
from teatree.config.agent_spawn import AgentConfig, AgentRouteCandidate, InvalidAgentConfigError
from teatree.core.models import ConfigSetting, Mode, ModeOverride, Session, Task, TaskAttempt, UsageWindowState
from teatree.core.models.known_issue import KnownIssue
from teatree.llm.anthropic_limits import LimitCause, LimitMatch
from tests.factories import planned_ticket
from tests.teatree_agents._route_fakes import SECOND_LIKE, register_stub_harnesses, routed_by

_SESSION_LIMIT = LimitMatch(phrase="five_hour", cause=LimitCause.SUBSCRIPTION_SESSION)
_METERED_THEN_CLAUDE = AgentConfig(
    skill_models={
        "code": (
            AgentRouteCandidate(SECOND_LIKE, "second-model"),
            AgentRouteCandidate("claude_sdk", "claude-opus-5-5"),
        )
    }
)


class TestTokenOutageIsLaneAware(TestCase):
    def setUp(self) -> None:
        Mode.objects.create(name="token-outage", entries={"inbox": True})
        ConfigSetting.objects.set_value("agent_harness_provider", "subscription_oauth")
        register_stub_harnesses(self, SECOND_LIKE, capabilities=HarnessCapabilities(metered_lane=True))
        ticket = planned_ticket()
        self.task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")

    def _park_the_subscription_lane(self, config: AgentConfig = _METERED_THEN_CLAUDE) -> None:
        with routed_by(config):
            park_task_on_limit(self.task, _SESSION_LIMIT, lane=TaskAttempt.Lane.SUBSCRIPTION)

    def test_an_available_route_on_another_lane_keeps_the_factory_running(self) -> None:
        self._park_the_subscription_lane()

        assert ModeOverride.objects.current() is None

    def test_with_no_route_the_preset_engages(self) -> None:
        self._park_the_subscription_lane(AgentConfig())

        assert ModeOverride.objects.current().preset_name == "token-outage"

    def test_a_windowed_other_lane_engages_the_preset(self) -> None:
        UsageWindowState.record_limit(
            lane=TaskAttempt.Lane.METERED, cause="subscription_weekly", resets_at=timezone.now() + timedelta(days=2)
        )

        self._park_the_subscription_lane()

        assert ModeOverride.objects.current().preset_name == "token-outage"

    def test_an_unreadable_route_table_engages_the_preset(self) -> None:
        with patch.object(harness_dispatch_mod, "resolve_agent_config", side_effect=InvalidAgentConfigError("bad")):
            park_task_on_limit(self.task, _SESSION_LIMIT, lane=TaskAttempt.Lane.SUBSCRIPTION)

        assert ModeOverride.objects.current().preset_name == "token-outage"

    def test_a_refused_api_key_pages_a_person_and_engages_no_preset(self) -> None:
        refused_key = LimitMatch(phrase="http 401", cause=LimitCause.PROVIDER_ACCESS_DENIED)

        with routed_by(AgentConfig()):
            park_task_on_limit(self.task, refused_key, lane=TaskAttempt.Lane.METERED)

        assert ModeOverride.objects.current() is None
        assert KnownIssue.objects.open().filter(kind="access_refused").count() == 1
