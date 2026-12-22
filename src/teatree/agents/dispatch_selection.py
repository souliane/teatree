"""The dispatch selected before its harness is built."""

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from teatree.agents.harness_registry import HarnessRejection

if TYPE_CHECKING:
    from teatree.agents.harness import Harness
    from teatree.agents.harness_build_context import HarnessBuildContext
    from teatree.agents.harness_registry import HarnessSelection, HarnessSpec
    from teatree.agents.model_tiering import SpawnModelSelection
    from teatree.config import AgentHarnessProvider
    from teatree.config.agent_spawn import AgentRouteCandidate
    from teatree.core.models import Task


@dataclass(frozen=True, slots=True)
class DispatchRequest:
    task: "Task | None"
    phase: str | None
    skills: list[str]
    overlay: str | None = None
    confirmed: bool = False


@dataclass(frozen=True, slots=True)
class SkillRouteSelection:
    source_skill: str
    index: int
    candidate: "AgentRouteCandidate"
    selection: "HarnessSelection"
    provider: "AgentHarnessProvider | None"
    has_later_candidate: bool
    context: "HarnessBuildContext"
    concrete_model: str


@dataclass(frozen=True, slots=True)
class EligibleCandidate:
    selection: "HarnessSelection"
    provider: "AgentHarnessProvider | None"
    context: "HarnessBuildContext"
    concrete_model: str


def tried_model_rejection(
    spec: "HarnessSpec", context: "HarnessBuildContext", model: str, tried: frozenset[tuple[str, str]]
) -> HarnessRejection | None:
    if any(
        previous == model or (previous and spec.concrete_model(replace(context, model=previous)) == model)
        for name, previous in tried
        if name == spec.name
    ):
        return HarnessRejection(spec.name, f"{model} already failed on this step")
    return None


@dataclass(frozen=True, slots=True)
class DispatchHarness:
    """One resolved transport and the credential/model route that built it."""

    harness: "Harness"
    name: str
    provider: "AgentHarnessProvider | None"
    model: str | None = None
    spawn_selection: "SpawnModelSelection | None" = None
    effort: str | None = None
    route_source_skill: str = ""
    route_candidate_index: int | None = None
    has_later_candidate: bool = False
    rejected: "tuple[HarnessRejection, ...]" = ()
    availability_provider: str = ""
    held_pools: frozenset[int] = frozenset()
    selected_model: str = ""

    @property
    def recorded_model(self) -> str:
        """The model an attempt records: the one its backend runs, else the route's."""
        return self.selected_model or self.model or ""


@dataclass(frozen=True, slots=True)
class DispatchSelection:
    selection: "HarnessSelection"
    context: "HarnessBuildContext"
    provider: "AgentHarnessProvider | None"
    route: SkillRouteSelection | None = None
    spawn: "SpawnModelSelection | None" = None
    default: bool = False
    model: str = ""

    @property
    def pair(self) -> tuple[str, str]:
        return self.selection.spec.name, self.model

    def built(self, harness: "Harness", *, held_pools: frozenset[int]) -> DispatchHarness:
        if self.route is None:
            name = self.selection.spec.name
            return DispatchHarness(harness, name, self.provider, spawn_selection=self.spawn, selected_model=self.model)
        route = self.route
        return DispatchHarness(
            harness=harness,
            name=route.candidate.harness,
            provider=self.provider,
            model=route.candidate.model or None,
            effort=route.candidate.effort,
            route_source_skill=route.source_skill,
            route_candidate_index=route.index,
            has_later_candidate=route.has_later_candidate,
            rejected=self.selection.rejected,
            availability_provider=self.context.provider,
            held_pools=held_pools,
            selected_model=self.model,
        )
