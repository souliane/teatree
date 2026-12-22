"""A routed task whose candidates are only waiting parks until the first can run; a permanent refusal fails."""

from dataclasses import replace
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.test import TestCase
from django.utils import timezone

import teatree.agents.harness_dispatch as harness_dispatch_mod
import teatree.agents.harness_provider as harness_provider_mod
from teatree.agents import harness_registry
from teatree.agents.harness_build_context import HarnessBuildContext
from teatree.agents.harness_registry import HarnessCapabilities, HarnessSpec, NoAvailableHarnessError, register_harness
from teatree.agents.runner import _resolve_backend_or_failure
from teatree.agents.skill_routing import QUOTA_AUTH_HOLD, RouteAvailabilityScope, record_route_unavailable
from teatree.config import AgentHarnessProvider, get_effective_settings
from teatree.config.agent_spawn import AgentRouteCandidate
from teatree.core.models import LIMIT_PARKED_PREFIX, ConfigSetting, Mode, Session, Task, TaskAttempt, UsageWindowState
from teatree.llm.credentials import CredentialError
from tests.factories import planned_ticket
from tests.teatree_agents._route_fakes import (
    CLAUDE_LIKE,
    SECOND_LIKE,
    StubHarness,
    register_stub_harnesses,
    route_config,
    routed_by,
)
from tests.teatree_agents._sdk_fake import FakeHarnessSession

_PHASE = "debugging"


class TestRouteCandidatesThatAreOnlyWaiting(TestCase):
    def setUp(self) -> None:
        register_stub_harnesses(self, SECOND_LIKE, CLAUDE_LIKE)
        Mode.objects.create(name="token-outage", entries={"inbox": True})
        ConfigSetting.objects.set_value("agent_route_order", ["subscription"])

    def _task(self, *, claude_only: bool = False) -> Task:
        ticket = planned_ticket(extra={"claude_only": True} if claude_only else {})
        return Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase=_PHASE)

    @staticmethod
    def _hold_second(task: Task) -> None:
        candidate = AgentRouteCandidate(SECOND_LIKE, f"{SECOND_LIKE}-model")
        overlay = task.ticket.overlay or ""
        record_route_unavailable(
            RouteAvailabilityScope(overlay, _PHASE), candidate, "quota exhausted", retry_after=QUOTA_AUTH_HOLD
        )

    @staticmethod
    def _window_claude(hours: int) -> UsageWindowState:
        return UsageWindowState.record_limit(
            lane="", cause="subscription_session", resets_at=timezone.now() + timedelta(hours=hours)
        )

    def _dispatch(self, task: Task, *harnesses: str) -> TaskAttempt:
        with routed_by(route_config("route-skill", *harnesses)):
            outcome = _resolve_backend_or_failure(task, phase=_PHASE, skills=["route-skill"])
        assert isinstance(outcome, TaskAttempt)
        return outcome

    def _register_resolved_paid_harness(self) -> None:
        name = "resolved_paid"
        capabilities = HarnessCapabilities()
        register_harness(
            HarnessSpec(
                name=name,
                factory=lambda _context: StubHarness(capabilities, FakeHarnessSession),
                capabilities=capabilities,
                valid_providers=frozenset(
                    {AgentHarnessProvider.API_KEY.value, AgentHarnessProvider.SUBSCRIPTION_OAUTH.value}
                ),
            )
        )
        self.addCleanup(harness_registry._REGISTRY.pop, name, None)

    def _register_metered_harness(self, name: str) -> None:
        capabilities = HarnessCapabilities(metered_lane=True)
        register_harness(
            HarnessSpec(
                name=name,
                factory=lambda _context: StubHarness(capabilities, FakeHarnessSession),
                capabilities=capabilities,
                allows_provider=False,
            )
        )
        self.addCleanup(harness_registry._REGISTRY.pop, name, None)

    def _another_lane_can_dispatch(self, *harnesses: str) -> bool:
        settings = replace(
            get_effective_settings(None),
            agent_harness=SECOND_LIKE,
            agent_harness_provider=None,
            agent_route_order=["subscription"],
        )
        with (
            patch.object(harness_dispatch_mod, "get_effective_settings", return_value=settings),
            routed_by(route_config("route-skill", *harnesses)),
        ):
            return harness_dispatch_mod.another_lane_can_dispatch(TaskAttempt.Lane.SUBSCRIPTION)

    def test_a_metered_primary_route_counts_as_an_open_lane_without_authorization(self) -> None:
        self._register_metered_harness("metered_side")

        assert self._another_lane_can_dispatch("metered_side", SECOND_LIKE)

    def test_overlay_phase_candidates_gate_a_later_metered_lane(self) -> None:
        self._register_metered_harness("metered_phase")
        settings = replace(get_effective_settings(None), agent_route_order=["subscription"])
        context = HarnessBuildContext(settings=settings, phase=_PHASE)

        with pytest.raises(NoAvailableHarnessError) as refused:
            harness_dispatch_mod.candidate_selection(context, ["missing_first", "metered_phase"])

        assert "paid order" in str(refused.value)

    def test_overlay_phase_candidates_refuse_a_later_metered_lane_without_settings(self) -> None:
        self._register_metered_harness("metered_phase")

        with pytest.raises(NoAvailableHarnessError) as refused:
            harness_dispatch_mod.candidate_selection(
                HarnessBuildContext(phase=_PHASE), ["missing_first", "metered_phase"]
            )

        assert "paid order" in str(refused.value)

    def test_a_later_candidate_without_credentials_is_rejected_not_raised(self) -> None:
        self._register_resolved_paid_harness()
        context = HarnessBuildContext(settings=get_effective_settings(None), phase=_PHASE)

        with (
            patch.object(
                harness_provider_mod, "resolve_credential_provider", side_effect=CredentialError("no API key")
            ),
            pytest.raises(NoAvailableHarnessError) as refused,
        ):
            harness_dispatch_mod.candidate_selection(context, ["missing_first", "resolved_paid"])

        assert "no API key" in str(refused.value)

    def test_overlay_phase_candidates_allow_a_metered_first_candidate_without_authorization(self) -> None:
        self._register_metered_harness("metered_phase")
        context = HarnessBuildContext(settings=get_effective_settings(None), phase=_PHASE)

        selection = harness_dispatch_mod.candidate_selection(context, ["metered_phase", SECOND_LIKE])

        assert selection is not None
        assert selection.spec.name == "metered_phase"

    def test_overlay_phase_candidates_allow_a_later_free_lane_without_settings(self) -> None:
        selection = harness_dispatch_mod.candidate_selection(
            HarnessBuildContext(phase=_PHASE), ["missing_first", SECOND_LIKE]
        )

        assert selection is not None
        assert selection.spec.name == SECOND_LIKE

    def test_overlay_phase_candidates_never_hand_a_windowed_lane_to_a_configured_metered_one(self) -> None:
        self._register_metered_harness("metered_phase")
        self._window_claude(3)
        context = HarnessBuildContext(settings=get_effective_settings(None), phase=_PHASE)

        with pytest.raises(NoAvailableHarnessError) as refused:
            harness_dispatch_mod.candidate_selection(context, [CLAUDE_LIKE, "metered_phase"])

        assert "paid order" in str(refused.value)

    def test_overlay_phase_candidates_with_no_open_lane_wait_for_the_window_reset(self) -> None:
        window = self._window_claude(3)
        context = HarnessBuildContext(settings=get_effective_settings(None), phase=_PHASE)

        with pytest.raises(NoAvailableHarnessError) as refused:
            harness_dispatch_mod.candidate_selection(context, [CLAUDE_LIKE])

        assert [rejection.retry_at for rejection in refused.value.rejected] == [window.resets_at]

    def test_a_dispatch_whose_phase_candidates_have_no_open_lane_parks_to_the_window_reset(self) -> None:
        window = self._window_claude(3)
        task = self._task()

        with patch.object(harness_dispatch_mod, "overlay_phase_candidates", return_value=[CLAUDE_LIKE]):
            attempt = _resolve_backend_or_failure(task, phase=_PHASE, skills=[])

        task.refresh_from_db()
        assert isinstance(attempt, TaskAttempt)
        assert attempt.error.startswith(LIMIT_PARKED_PREFIX)
        assert task.not_before == window.resets_at

    def test_the_third_consecutive_usage_limit_hold_remains_parked(self) -> None:
        task = self._task()
        self._hold_second(task)
        self._window_claude(3)

        first = self._dispatch(task, SECOND_LIKE, CLAUDE_LIKE)
        second = self._dispatch(task, SECOND_LIKE, CLAUDE_LIKE)
        third = self._dispatch(task, SECOND_LIKE, CLAUDE_LIKE)

        task.refresh_from_db()
        assert first.error.startswith(LIMIT_PARKED_PREFIX)
        assert second.error.startswith(LIMIT_PARKED_PREFIX)
        assert third.error.startswith(LIMIT_PARKED_PREFIX)
        assert task.status == Task.Status.PENDING
        assert task.not_before is not None
        assert task.not_before > timezone.now()

    def test_a_real_run_between_hold_parks_starts_a_new_count(self) -> None:
        task = self._task()
        self._hold_second(task)
        self._window_claude(3)
        self._dispatch(task, SECOND_LIKE, CLAUDE_LIKE)
        self._dispatch(task, SECOND_LIKE, CLAUDE_LIKE)
        TaskAttempt.objects.create(task=task, ended_at=timezone.now(), exit_code=1, error="harness_crash")

        attempt = self._dispatch(task, SECOND_LIKE, CLAUDE_LIKE)

        task.refresh_from_db()
        assert attempt.error.startswith(LIMIT_PARKED_PREFIX)
        assert task.status == Task.Status.PENDING
