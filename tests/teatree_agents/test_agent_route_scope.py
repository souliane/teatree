from types import SimpleNamespace
from typing import cast

from django.test import TestCase

from teatree.agents import harness_registry
from teatree.agents.harness import Harness
from teatree.agents.harness_build_context import HarnessBuildContext
from teatree.agents.harness_dispatch import resolve_dispatch_harness
from teatree.agents.harness_registry import HarnessCapabilities, HarnessSpec, register_harness
from teatree.core.models import Session, Task, Ticket
from tests._control_store import bound_control_store

_HARNESS = "second_like_419"


def _build_harness(_context: HarnessBuildContext) -> Harness:
    return cast("Harness", SimpleNamespace(capabilities=HarnessCapabilities()))


class TestAgentRouteScope(TestCase):
    def test_dispatch_reads_the_global_route_even_when_a_scoped_row_exists(self) -> None:
        register_harness(HarnessSpec(name=_HARNESS, factory=_build_harness, capabilities=HarnessCapabilities()))
        self.addCleanup(harness_registry._REGISTRY.pop, _HARNESS, None)
        ticket = Ticket.objects.create(overlay="t3-teatree")
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")
        store = bound_control_store(self)
        store.set_setting(
            "agent_skill_models", {"code": [{"harness": _HARNESS, "model": "gpt-6.1-sol", "tier": "balanced"}]}
        )
        store.set_setting(
            "agent_skill_models",
            {"code": [{"harness": _HARNESS, "model": "gpt-5.6-sol", "tier": "balanced"}]},
            scope="t3-teatree",
        )

        dispatch = resolve_dispatch_harness(task, phase="coding", skills=["code"])

        assert dispatch.model == "gpt-6.1-sol"
