from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from unittest.mock import patch

from django.core.exceptions import ImproperlyConfigured
from django.test import TestCase

from teatree.agents.harness_registry import HarnessCapabilities, HarnessSpec
from teatree.config.agent_spawn import AgentRouteCandidate
from teatree.core.models import TaskAttempt
from teatree.core.overlay_loader import get_overlay
from tests._routed_dispatch_kit import (
    ROUTE_SKILL,
    ScriptedHarness,
    admit_route_fallback_loop,
    finished_run,
    install_skill_root,
    new_planned_task,
    register_fake_harness,
    route_entries,
    use_config_db,
)

OVERLAY_NAME = "t3-teatree"
FIRST = AgentRouteCandidate("first_like_hook", "first-model")
SECOND = AgentRouteCandidate("second_like_hook", "second-model")


@contextmanager
def without_hook(attribute: str) -> Iterator[None]:
    with patch.object(get_overlay(OVERLAY_NAME), attribute, None):
        yield


@contextmanager
def discovery_failing() -> Iterator[None]:
    refused = ImproperlyConfigured("no overlay")
    # The route chooser binds the lookup at import, so it is refused where it is read too.
    with (
        patch("teatree.core.overlay_loader.get_all_overlays", side_effect=refused),
        patch("teatree.agents.skill_routing.get_all_overlays", side_effect=refused),
    ):
        yield


class TwoCandidateRouteCase(TestCase):
    def setUp(self) -> None:
        for candidate in (FIRST, SECOND):
            register_fake_harness(
                self,
                HarnessSpec(
                    name=candidate.harness,
                    factory=lambda _context: ScriptedHarness(HarnessCapabilities(), finished_run("{}")),
                    capabilities=HarnessCapabilities(),
                    allows_provider=False,
                ),
            )
        use_config_db(self, {ROUTE_SKILL: route_entries((FIRST, SECOND))})
        install_skill_root(self)
        admit_route_fallback_loop()
        self.task = new_planned_task()

    def fail_on_first_candidate(self, error: str, *, ended_at: datetime | None = None) -> None:
        TaskAttempt.objects.create(
            task=self.task,
            exit_code=1,
            error=error,
            ended_at=ended_at,
            selected_harness=FIRST.harness,
            selected_model=FIRST.model,
            route_candidate_index=0,
            route_source_skill=ROUTE_SKILL,
        )
