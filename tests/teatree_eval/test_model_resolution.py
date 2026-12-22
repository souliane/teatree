"""Resolution precedence for an eval scenario's model: model > tier > phase > default.

Asserts via TIERS and the :data:`tier_models()` constant — never a concrete
model-id literal — so adopting a new model needs zero test edits here.
"""

from pathlib import Path
from unittest.mock import patch

import pytest

from teatree.agents.model_tiering import DEFAULT_TIER, tier_models
from teatree.cli.eval.run_dispatch import _resolve_per_scenario_model
from teatree.cli.eval.run_modes import with_model
from teatree.config.registries import COLD_SETTINGS
from teatree.eval.model_resolution import resolve_eval_model, resolve_pydantic_ai_spec_model, resolve_spec_model
from teatree.eval.model_variant import ModelVariantError
from teatree.eval.models import EvalSpec
from teatree.eval.presets import Preset
from tests._control_store import ControlStore
from tests._sonnet_only_tiers import SONNET, sonnet_only_tiers


def _spec(*, model: str = "", tier: str = "", phase: str = "") -> EvalSpec:
    return EvalSpec(
        name="s",
        scenario="sc",
        agent_path="skills/code/SKILL.md",
        prompt="p",
        matchers=(),
        source_path=Path("evals/scenarios/x.yaml"),
        model=model,
        tier=tier,
        phase=phase,
    )


class TestResolveEvalModel:
    def test_unavailable_scenario_model_alias_is_rejected(self) -> None:
        with sonnet_only_tiers(), pytest.raises(ModelVariantError, match="unavailable model alias 'opus'"):
            resolve_eval_model(_spec(model="opus"))

    def test_explicit_model_wins_over_everything(self) -> None:
        spec = _spec(model="claude-pinned-id@xhigh", tier="cheap", phase="planning")
        assert resolve_eval_model(spec) == "claude-pinned-id@xhigh"

    def test_tier_resolves_through_the_constant(self) -> None:
        for tier, model in tier_models().items():
            assert resolve_eval_model(_spec(tier=tier)) == model

    def test_tier_wins_over_phase(self) -> None:
        # tier=cheap beats phase=planning (which would be frontier).
        spec = _spec(tier="cheap", phase="planning")
        assert resolve_eval_model(spec) == tier_models()["cheap"]

    def test_phase_resolves_via_its_default_tier(self) -> None:
        # planning -> frontier; testing -> balanced; requesting_review -> cheap.
        assert resolve_eval_model(_spec(phase="planning")) == tier_models()["frontier"]
        assert resolve_eval_model(_spec(phase="testing")) == tier_models()["balanced"]
        assert resolve_eval_model(_spec(phase="requesting_review")) == tier_models()["cheap"]

    def test_unmapped_phase_falls_back_to_default_tier(self) -> None:
        assert resolve_eval_model(_spec(phase="scoping")) == tier_models()[DEFAULT_TIER]

    def test_nothing_declared_is_default_tier(self) -> None:
        assert resolve_eval_model(_spec()) == tier_models()[DEFAULT_TIER]

    def test_tier_honours_db_override(self, control_store: ControlStore) -> None:
        control_store.set_setting("agent_tier_models", {"frontier": "sentinel-x"})
        assert resolve_eval_model(_spec(tier="frontier")) == "sentinel-x"

    def test_phase_honours_db_override(self, control_store: ControlStore) -> None:
        # A single tier override flows to a phase-based scenario too (planning →
        # frontier → the overridden id), proving the single-source indirection.
        control_store.set_setting("agent_tier_models", {"frontier": "sentinel-x"})
        assert resolve_eval_model(_spec(phase="planning")) == "sentinel-x"


class TestResolveSpecModel:
    def test_cli_fold_keeps_the_phase_tier_for_pydantic_lane(self) -> None:
        defaults = COLD_SETTINGS["agent_pydantic_ai_tier_models"].default
        with patch.dict(defaults, {"frontier": "vendor/frontier", "balanced": "vendor/balanced"}):
            folded = _resolve_per_scenario_model(_spec(phase="planning"), preset=None)
            assert resolve_pydantic_ai_spec_model(folded, configured_model=None) == "vendor/frontier"

    def test_cli_preset_fold_keeps_its_selected_tier_for_pydantic_lane(self) -> None:
        defaults = COLD_SETTINGS["agent_pydantic_ai_tier_models"].default
        with patch.dict(defaults, {"cheap": "vendor/cheap", "frontier": "vendor/frontier"}):
            folded = _resolve_per_scenario_model(_spec(phase="planning"), preset=Preset(name="cheap", tier="cheap"))
            assert resolve_pydantic_ai_spec_model(folded, configured_model=None) == "vendor/cheap"

    def test_phase_tier_survives_equal_claude_model_ids_for_pydantic_lane(self) -> None:
        defaults = COLD_SETTINGS["agent_pydantic_ai_tier_models"].default
        with patch.dict(defaults, {"frontier": "vendor/frontier", "balanced": "vendor/balanced"}):
            spec = _spec(phase="planning")
            assert resolve_pydantic_ai_spec_model(spec, configured_model=None) == "vendor/frontier"

    def test_explicit_model_pin_wins_even_when_it_matches_the_phase_model(self) -> None:
        defaults = COLD_SETTINGS["agent_pydantic_ai_tier_models"].default
        with sonnet_only_tiers(), patch.dict(defaults, {"frontier": "vendor/frontier", "balanced": "vendor/balanced"}):
            spec = _spec(model=SONNET, phase="planning")
            assert resolve_pydantic_ai_spec_model(spec, configured_model=None) == "vendor/balanced"

    def test_explicit_override_clears_an_earlier_folded_tier(self) -> None:
        defaults = COLD_SETTINGS["agent_pydantic_ai_tier_models"].default
        with patch.dict(defaults, {"frontier": "vendor/frontier", "balanced": "vendor/balanced"}):
            folded = resolve_spec_model(_spec(phase="planning"))
            overridden = with_model(folded, tier_models()["balanced"])
            assert resolve_pydantic_ai_spec_model(overridden, configured_model=None) == "vendor/balanced"

    def test_folds_the_resolved_id_onto_the_spec(self) -> None:
        # The shared fresh-run opener returns a spec whose ``model`` is the concrete
        # resolved id, leaving every other field untouched.
        resolved = resolve_spec_model(_spec(tier="cheap"))
        assert resolved.model == tier_models()["cheap"]
        assert resolved.tier == "cheap"

    def test_is_a_noop_when_model_already_concrete(self) -> None:
        # A spec that already pins a concrete ``model`` (matrix/--model lanes) is
        # returned with that pin unchanged.
        assert resolve_spec_model(_spec(model="claude-pinned-id@xhigh")).model == "claude-pinned-id@xhigh"
