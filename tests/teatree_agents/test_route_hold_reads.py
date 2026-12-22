"""A route hold the control database cannot read is unknown, never absent: the route waits instead of serving."""

from contextlib import AbstractContextManager
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.db import OperationalError
from django.test import TestCase
from django.utils import timezone

from teatree.agents.harness_build_context import HarnessBuildContext
from teatree.agents.harness_registry import HarnessSelection, NoAvailableHarnessError, select_harness
from teatree.agents.skill_routing import (
    QUOTA_AUTH_HOLD,
    UNAVAILABLE_TTL,
    RouteAvailabilityScope,
    record_route_unavailable,
)
from teatree.config.agent_spawn import AgentRouteCandidate
from teatree.core.models import AgentAccountRouteAvailability, AgentRouteAvailability
from teatree.utils.secrets import INSTANCE_ACCOUNT_OWNER
from tests.teatree_agents._route_fakes import register_stub_harnesses

_HOLD = "api_error_status=429"


def _refused_read(
    hold_model: type[AgentRouteAvailability] | type[AgentAccountRouteAvailability] = AgentRouteAvailability,
) -> AbstractContextManager[object]:
    return patch.object(hold_model.objects, "filter", side_effect=OperationalError("read refused"))


class TestAnUnreadRouteHold(TestCase):
    def setUp(self) -> None:
        register_stub_harnesses(self, "sample")
        self.candidate = AgentRouteCandidate("sample", "standard", "subscription_oauth")

    def _select(self) -> HarnessSelection:
        context = HarnessBuildContext(
            overlay="example", model="standard", provider="subscription_oauth", account_owner=INSTANCE_ACCOUNT_OWNER
        )
        return select_harness(["sample"], context)

    def test_a_cached_hold_still_refuses_the_route_with_its_deadline(self) -> None:
        scope = RouteAvailabilityScope("example", account_owner=INSTANCE_ACCOUNT_OWNER)
        record_route_unavailable(scope, self.candidate, _HOLD, retry_after=QUOTA_AUTH_HOLD)
        deadline = AgentAccountRouteAvailability.objects.get().retry_at

        with _refused_read(AgentAccountRouteAvailability), pytest.raises(NoAvailableHarnessError) as refused:
            self._select()

        [rejection] = refused.value.rejected
        assert (rejection.reason, rejection.retry_at, rejection.held) == (_HOLD, deadline, True)

    def test_a_refused_first_read_waits_briefly_and_the_next_read_finds_the_hold(self) -> None:
        now = timezone.now()
        AgentRouteAvailability.objects.create(
            overlay="example",
            harness="sample",
            provider="subscription_oauth",
            model="standard",
            unavailable_reason=_HOLD,
            observed_at=now,
            retry_at=now + QUOTA_AUTH_HOLD,
        )

        with _refused_read(), pytest.raises(NoAvailableHarnessError) as unread:
            self._select()
        [rejection] = unread.value.rejected
        assert "unreadable" in rejection.reason
        assert not rejection.held
        assert rejection.retry_at is not None
        assert rejection.retry_at <= timezone.now() + UNAVAILABLE_TTL + timedelta(seconds=1)

        with pytest.raises(NoAvailableHarnessError) as held:
            self._select()
        [rejection] = held.value.rejected
        assert (rejection.reason, rejection.retry_at, rejection.held) == (_HOLD, now + QUOTA_AUTH_HOLD, True)
