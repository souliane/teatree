"""A dispatch resolves its ordered agent route from the phase's own skill: no phase's loaded skills make the router refuse."""

import contextlib
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import patch

from django.test import TestCase

from teatree.agents import harness_dispatch, harness_registry
from teatree.agents.harness import Harness
from teatree.agents.harness_build_context import HarnessBuildContext
from teatree.agents.harness_dispatch import DispatchHarness, resolve_dispatch_harness
from teatree.agents.harness_registry import HarnessCapabilities, HarnessSpec, NoAvailableHarnessError, register_harness
from teatree.agents.skill_bundle import configured_lifecycle_skill, resolve_skill_bundle
from teatree.config.agent_spawn import AgentRouteCandidate
from teatree.core.modelkit.phases import CANONICAL_PHASES, SUBAGENT_BY_PHASE
from teatree.core.models import Session, Task, Ticket
from teatree.skill_support.index import build_skill_index
from teatree.skill_support.loading import _PHASE_TO_SKILL
from tests._routed_dispatch_kit import use_config_db

type _Route = tuple[str, tuple[AgentRouteCandidate, ...]] | None

_REPO = Path(__file__).resolve().parents[2]
_SKILL_ROOTS = [_REPO / "skills", _REPO / "skills"]
_ROUTED_HARNESS = "route_owner_probe"
# The lifecycle skills an instance routes; the built-in default ships no route table.
_ROUTED_SKILLS = (
    "ticket",
    "architecture-design",
    "code",
    "test",
    "e2e",
    "review",
    "ship",
    "debug",
    "review-request",
    "retro",
)
_PHASES = sorted({*CANONICAL_PHASES, *_PHASE_TO_SKILL, *(phase for _role, phase in SUBAGENT_BY_PHASE)})


def _build_harness(_context: HarnessBuildContext) -> Harness:
    return cast("Harness", SimpleNamespace(capabilities=HarnessCapabilities()))


def _recording[**P, R](function: Callable[P, R], seen: list[R]) -> Callable[P, R]:
    def record(*args: P.args, **kwargs: P.kwargs) -> R:
        result = function(*args, **kwargs)
        seen.append(result)
        return result

    return record


class TestPhaseAgentRouteOwner(TestCase):
    def setUp(self) -> None:
        register_harness(HarnessSpec(name=_ROUTED_HARNESS, factory=_build_harness, capabilities=HarnessCapabilities()))
        self.addCleanup(harness_registry._REGISTRY.pop, _ROUTED_HARNESS, None)
        candidate = {"harness": _ROUTED_HARNESS, "model": "gpt-6.1-sol", "tier": "balanced"}
        use_config_db(self, {skill: [candidate] for skill in _ROUTED_SKILLS})
        self.enterContext(patch("teatree.agents.harness_dispatch.harness_skills_dirs", return_value=_SKILL_ROOTS))
        self.index = build_skill_index(_SKILL_ROOTS)

    def dispatch(self, phase: str) -> tuple[list[str], DispatchHarness]:
        ticket = Ticket.objects.create(overlay="t3-teatree")
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase=phase)
        skills = resolve_skill_bundle(phase=phase, overlay_skill_metadata={}, skill_index=self.index)
        return skills, resolve_dispatch_harness(task, phase=phase, skills=skills)

    def route_owner(self, phase: str) -> str | None:
        resolved: list[_Route] = []
        recorder = _recording(harness_dispatch.resolve_skill_route, resolved)
        # a phase pinned to another harness than the probe rejects the candidate after its owner was resolved
        with (
            patch.object(harness_dispatch, "resolve_skill_route", recorder),
            contextlib.suppress(NoAvailableHarnessError),
        ):
            self.dispatch(phase)
        (route,) = resolved
        return route[0] if route else None

    def test_an_e2e_review_dispatch_is_not_refused_for_loading_the_review_and_e2e_routes(self) -> None:
        skills, dispatch = self.dispatch("e2e_reviewing")

        assert {"review", "e2e"} <= set(skills)
        assert dispatch.route_source_skill in {"", "e2e-review"}

    def test_every_phase_is_routed_by_its_own_lifecycle_skill_or_by_no_skill_route(self) -> None:
        assert "e2e_reviewing" in _PHASES

        owners = {phase: self.route_owner(phase) for phase in _PHASES}

        assert {
            phase: owner for phase, owner in owners.items() if owner not in {None, configured_lifecycle_skill(phase)}
        } == {}
