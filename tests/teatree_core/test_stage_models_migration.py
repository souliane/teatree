"""The 0037 data migration folds the per-phase model and harness rows into one stage row per scope."""

from importlib import import_module

from django.apps import apps
from django.db import connection
from django.test import TestCase

from teatree.agents.model_tiering import resolve_phase_harness, resolve_spawn_effort, resolve_spawn_model
from teatree.config import AgentHarness
from teatree.core.models import ConfigSetting
from tests._control_store import bound_control_store
from tests._distinct_tiers import DISTINCT_TIER_EFFORT, DISTINCT_TIER_MODELS

_MIGRATION = import_module("teatree.core.migrations.0037_stage_models")
_CLAUDE, _PYDANTIC = AgentHarness.CLAUDE_SDK.value, AgentHarness.PYDANTIC_AI.value
_PHASE_MODELS = {"reviewing": "cheap", "testing": "", "coding": "claude-sonnet-5-5"}
_PHASE_HARNESS = {"reviewing": _PYDANTIC, "testing": "inherit"}


class TestTheStageRowCarriesBothPerPhaseRows(TestCase):
    def setUp(self) -> None:
        ConfigSetting.objects.create(key="agent_phase_models", value=_PHASE_MODELS)
        ConfigSetting.objects.create(key="agent_phase_harness", value=_PHASE_HARNESS)
        ConfigSetting.objects.create(key="agent_phase_harness", value={"coding": _PYDANTIC}, scope="demo")

    def _stored(self) -> dict[tuple[str, str], object]:
        rows = ConfigSetting.objects.filter(key__in=("agent_stage_models", *_MIGRATION.FIELD_OF))
        return {(row.scope, row.key): row.value for row in rows}

    def test_each_scope_gets_one_stage_row_holding_every_field_it_stored(self) -> None:
        _MIGRATION.forwards(apps, connection.schema_editor())

        assert self._stored() == {
            ("", "agent_stage_models"): {
                "reviewing": {"model": "cheap", "harness": _PYDANTIC},
                "testing": {"model": "", "harness": "inherit"},
                "coding": {"model": "claude-sonnet-5-5"},
            },
            ("demo", "agent_stage_models"): {"coding": {"harness": _PYDANTIC}},
        }

    def test_the_stage_row_resolves_every_phase_as_the_two_rows_did(self) -> None:
        _MIGRATION.forwards(apps, connection.schema_editor())
        bound_control_store(self).set_settings(
            {
                "agent_stage_models": ConfigSetting.objects.get(key="agent_stage_models", scope="").value,
                "agent_tier_models": DISTINCT_TIER_MODELS,
                "agent_tier_effort": DISTINCT_TIER_EFFORT,
            }
        )

        resolved = {
            phase: (
                resolve_spawn_model(phase, skills=[]),
                resolve_spawn_effort(phase, harness=_CLAUDE),
                resolve_phase_harness(_CLAUDE, phase),
            )
            for phase in ("reviewing", "testing", "coding", "planning")
        }

        assert resolved == {
            "reviewing": (DISTINCT_TIER_MODELS["cheap"], DISTINCT_TIER_EFFORT["cheap"], _PYDANTIC),
            "testing": (None, None, _CLAUDE),
            "coding": ("claude-sonnet-5-5", None, _CLAUDE),
            "planning": (DISTINCT_TIER_MODELS["frontier"], DISTINCT_TIER_EFFORT["frontier"], _CLAUDE),
        }
        assert resolve_phase_harness(_PYDANTIC, "testing") == _PYDANTIC

    def test_going_back_restores_the_two_rows(self) -> None:
        _MIGRATION.forwards(apps, connection.schema_editor())

        _MIGRATION.backwards(apps, connection.schema_editor())

        assert self._stored() == {
            ("", "agent_phase_models"): _PHASE_MODELS,
            ("", "agent_phase_harness"): _PHASE_HARNESS,
            ("demo", "agent_phase_harness"): {"coding": _PYDANTIC},
        }
