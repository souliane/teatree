"""Dispatch and the stall preview agree on the new default pair."""

import os
from dataclasses import replace
from typing import Never
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.agents import harness_registry
from teatree.agents.harness_build_context import HarnessBuildContext
from teatree.agents.harness_dispatch import resolve_dispatch_harness
from teatree.agents.harness_registry import HarnessCapabilities, HarnessSpec, register_harness
from teatree.core.models import ConfigSetting, Ticket
from teatree.core.models.stall_escalation import recovery_route
from tests._control_plane import CONTROL_PLANE
from tests._control_store import bound_control_store
from tests.teatree_agents._route_fakes import register_stub_harnesses
from tests.teatree_agents._sdk_fake import FakeHarnessSession
from tests.teatree_agents.test_paid_lanes import PaidLaneCase, _Harness
from tests.teatree_started_tickets.test_started_tickets import _outcome_of
from tests.teatree_started_tickets.test_started_tickets_stall_escalation import _stalled

_REFUSED = "would run an agent in this container"


def _on_the_endpoint(ticket: Ticket, model: str) -> None:
    for key, value in (
        ("agent_harness", "pydantic_ai"),
        ("agent_harness_provider", "openai_compatible"),
        ("openai_compatible_model", model),
    ):
        ConfigSetting.objects.set_value(key, value, scope=ticket.overlay)


class TestDefaultDispatchSelection(TestCase):
    def test_it_names_the_changed_default_pair_the_dispatcher_selects(self) -> None:
        register_stub_harnesses(self, "harness-two")
        store = bound_control_store(self)
        store.set_settings({"agent_stage_models": {"testing": {"harness": "inherit", "model": "model-two"}}})
        ticket = _stalled(907, on_route={"selected_harness": "harness-one", "selected_model": "model-one"})
        ConfigSetting.objects.set_value("agent_harness", "harness-two", scope=ticket.overlay)

        selection = resolve_dispatch_harness(ticket.newest_task(), phase="testing")

        assert selection.name == "harness-two"
        assert selection.spawn_selection is not None
        assert selection.spawn_selection.model == "model-two"
        spec = harness_registry.resolve_harness_spec("harness-two")

        def unexpected_build(_context: HarnessBuildContext) -> Never:
            msg = "the stall preview built a harness"
            raise AssertionError(msg)

        with patch.dict(harness_registry._REGISTRY, {"harness-two": replace(spec, factory=unexpected_build)}):
            outcome = _outcome_of(ticket)

        assert "Another route: harness-two model-two." in outcome.reason

    def test_a_default_its_factory_refuses_for_this_run_is_never_named_as_another_route(self) -> None:
        bound_control_store(self).set_setting("agent_stage_models", {"testing": {"harness": "inherit"}})
        ticket = _stalled(911, on_route={"selected_harness": "harness-one", "selected_model": "model-one"})
        _on_the_endpoint(ticket, "vendor/model-a")

        with patch.dict(os.environ, CONTROL_PLANE):
            with pytest.raises(harness_registry.NoAvailableHarnessError, match=_REFUSED):
                resolve_dispatch_harness(ticket.newest_task(), phase="testing")
            route = recovery_route(ticket, "testing", ticket.newest_task())

        assert route.candidate is None
        assert _REFUSED in route.sentence


class TestTheConcreteModelOfTheDefault(TestCase):
    def setUp(self) -> None:
        bound_control_store(self).set_setting("agent_stage_models", {"testing": {"harness": "inherit"}})

    def test_a_changed_endpoint_model_is_named_as_the_route_the_dispatcher_runs(self) -> None:
        ticket = _stalled(912, on_route={"selected_harness": "pydantic_ai", "selected_model": "vendor/model-a"})
        _on_the_endpoint(ticket, "vendor/model-b")

        route = recovery_route(ticket, "testing", ticket.newest_task())

        assert route.candidate == ("pydantic_ai", "vendor/model-b")
        assert resolve_dispatch_harness(ticket.newest_task(), phase="testing").selected_model == "vendor/model-b"

    def test_the_endpoint_model_that_already_failed_is_not_named_again(self) -> None:
        ticket = _stalled(913, on_route={"selected_harness": "pydantic_ai", "selected_model": "vendor/model-a"})
        _on_the_endpoint(ticket, "vendor/model-a")

        route = recovery_route(ticket, "testing", ticket.newest_task())

        assert route.candidate is None
        assert "vendor/model-a already failed on this step" in route.sentence


class TestTheAttemptRecordsTheModelItsBackendRuns(PaidLaneCase):
    def test_a_default_dispatch_records_the_backends_concrete_model(self) -> None:
        self.addCleanup(harness_registry._REGISTRY.pop, "endpoint_backend", None)
        register_harness(
            HarnessSpec(
                name="endpoint_backend",
                factory=lambda _context: _Harness(FakeHarnessSession, HarnessCapabilities()),
                concrete_model=lambda context: f"vendor/{context.model}",
            )
        )
        ConfigSetting.objects.set_value("agent_harness", "endpoint_backend")
        task = self.task()
        dispatch = resolve_dispatch_harness(task, phase="debugging", skills=["unrouted"])
        assert dispatch.spawn_selection is not None
        assert dispatch.spawn_selection.model

        attempt = self.run_task(task, skills=("unrouted",))

        assert attempt.selected_harness == "endpoint_backend"
        assert attempt.selected_model == f"vendor/{dispatch.spawn_selection.model}"
