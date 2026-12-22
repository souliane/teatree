from django.test import TestCase
from django.utils import timezone

from teatree.agents.skill_routing import (
    QUOTA_AUTH_HOLD,
    RouteAvailabilityScope,
    clear_route_availability_cache,
    route_availability,
)
from teatree.config.agent_spawn import AgentRouteCandidate
from teatree.core.models import AgentAccountRouteAvailability, AgentRouteAvailability
from teatree.utils.secrets import INSTANCE_ACCOUNT_OWNER


class TestCredentialRouteHolds(TestCase):
    def setUp(self) -> None:
        clear_route_availability_cache()
        self.addCleanup(clear_route_availability_cache)
        self.candidate = AgentRouteCandidate("sample", "standard", "subscription_oauth")

    def _record_hold(self, owner: str) -> None:
        now = timezone.now()
        store = AgentAccountRouteAvailability if owner else AgentRouteAvailability
        store.objects.create(
            overlay="example",
            harness=self.candidate.harness,
            provider=self.candidate.provider,
            model=self.candidate.model,
            **({"account_owner": owner} if owner else {}),
            unavailable_reason="api_error_status=429",
            observed_at=now,
            retry_at=now + QUOTA_AUTH_HOLD,
        )

    def _route_reason(self, owner: str) -> str | None:
        return route_availability(
            RouteAvailabilityScope("example", account_owner=owner), self.candidate, lambda: None
        ).reason

    def test_a_legacy_credential_hold_applies_to_instance_work(self) -> None:
        self._record_hold("")

        assert self._route_reason(INSTANCE_ACCOUNT_OWNER) == "api_error_status=429"
        assert self._route_reason("gitlab:ada") is None

    def test_a_hold_written_after_a_healthy_probe_reaches_the_signing_pool(self) -> None:
        assert self._route_reason(INSTANCE_ACCOUNT_OWNER) is None
        self._record_hold(INSTANCE_ACCOUNT_OWNER)

        assert self._route_reason(INSTANCE_ACCOUNT_OWNER) == "api_error_status=429"
        assert self._route_reason("gitlab:ada") is None
