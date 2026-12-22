"""A stored route the dispatcher cannot parse fails its task once, by name, instead of crashing the worker."""

from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.agents.runner import run_agent
from teatree.core.models import Session, Task, TaskAttempt
from teatree.types import SkillMetadata
from tests._control_store import ControlStore
from tests.factories import planned_ticket

_LEGACY_TIER_ONLY_ROUTE = {"code": [{"harness": "codex_app_server", "tier": "frontier"}]}


class TestALegacyRouteRow(TestCase):
    @pytest.fixture(autouse=True)
    def _legacy_row(self, control_store: ControlStore) -> None:
        control_store.set_setting("agent_skill_models", _LEGACY_TIER_ONLY_ROUTE)

    def test_the_task_fails_once_naming_the_unparseable_key(self) -> None:
        ticket = planned_ticket()
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="debugging")

        with (
            patch("teatree.agents.runner_skill_staging.resolve_skill_bundle", return_value=["code"]),
            patch.object(Task, "renew_lease", lambda self, **_kw: None),
        ):
            attempt = run_agent(task, phase="debugging", overlay_skill_metadata=SkillMetadata())

        task.refresh_from_db()
        assert TaskAttempt.objects.filter(task=task).count() == 1
        assert attempt.exit_code == 1
        assert "agent_skill_models['code'][0].model" in attempt.error
        assert task.status == Task.Status.FAILED
