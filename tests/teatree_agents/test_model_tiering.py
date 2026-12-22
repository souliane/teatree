"""Tests for per-phase model tiering by ABSTRACT TIER (§3).

Every phase resolves to a concrete model id via phase → tier → model, with the
single :data:`tier_models()` constant the only place a concrete id lives. These
tests assert via TIERS and the constant — never a concrete model-id string
literal — so adopting a new model needs zero test edits.

The ``[agent]`` overrides are DB-home: each is its own key in the
``ConfigSetting`` store, read Django-free via ``teatree.config.cold_reader``.
Tests seed the ``control_store`` rows the cold reader resolves through
``FACTORY_CONTROL_DB_URL``; a test that seeds nothing exercises the shipped-default path
(the autouse ``_isolate_env`` fixture leaves the cold reader with no DB).
"""

import ast
from pathlib import Path

import pytest
from django.test import TestCase

from teatree.agents import model_tiering
from teatree.agents.model_tiering import (
    DEFAULT_TIER,
    HARNESS_EFFORT_SCALE,
    ReasoningLevers,
    UnconfiguredOpenAICompatibleModelError,
    _resolve_pydantic_ai_tier,
    phase_models,
    reasoning_levers,
    resolve_fallback_model,
    resolve_phase_harness,
    resolve_pydantic_ai_model,
    resolve_spawn_effort,
    resolve_spawn_model,
    resolve_tier,
    resolve_tier_effort,
    tier_effort,
    tier_models,
)
from teatree.config import AgentHarness
from teatree.config.registries import (
    COLD_SETTINGS,
    VERIFICATION_PHASES,
    phase_harness_defaults,
    pydantic_ai_tier_models,
)
from teatree.config.resolution import effective_default
from teatree.core.modelkit.phases import KNOWN_PHASES
from teatree.core.models import ConfigSetting
from tests._control_store import ControlStore
from tests._distinct_tiers import DISTINCT_TIER_EFFORT, DISTINCT_TIER_MODELS


class TestTierConstantIsSingleSource:
    """:data:`tier_models()` is the only place concrete model ids live."""

    def test_three_named_tiers(self) -> None:
        assert set(tier_models()) == {"frontier", "balanced", "cheap"}

    def test_shipped_maps_have_no_module_level_aliases(self) -> None:
        assert model_tiering.tier_models() == COLD_SETTINGS["agent_tier_models"].default
        assert model_tiering.tier_effort() == COLD_SETTINGS["agent_tier_effort"].default
        stages = COLD_SETTINGS["agent_stage_models"].default
        assert model_tiering.phase_models() == {phase: choice["model"] for phase, choice in stages.items()}
        assert not hasattr(model_tiering, "TIER_MODELS")
        assert not hasattr(model_tiering, "TIER_EFFORT")
        assert not hasattr(model_tiering, "DEFAULT_PHASE_MODELS")
        assert not hasattr(model_tiering, "PHASE_HARNESS")

    def test_shipped_tier_models(self) -> None:
        assert tier_models() == {
            "frontier": "claude-opus-5-5",
            "balanced": "claude-sonnet-5-5",
            "cheap": "claude-haiku-5-5",
        }
        assert resolve_tier("frontier") == "claude-opus-5-5"

    def test_resolve_tier_reads_the_constant(self) -> None:
        for tier, model in tier_models().items():
            assert resolve_tier(tier) == model

    def test_unknown_tier_passes_through(self) -> None:
        # A concrete model id passed where a tier is expected is returned as-is —
        # the resolver never swallows a genuine id (or surfaces a typo downstream).
        assert resolve_tier(tier_models()["frontier"]) == tier_models()["frontier"]

    def test_default_tier_is_balanced(self) -> None:
        assert DEFAULT_TIER == "balanced"

    def test_config_overrides_a_tier(self, control_store: ControlStore) -> None:
        control_store.set_settings({"agent_tier_models": {"frontier": "sentinel-frontier-model"}})
        assert resolve_tier("frontier") == "sentinel-frontier-model"
        # An un-overridden tier still reads the shipped default.
        assert resolve_tier("balanced") == tier_models()["balanced"]


class TestDefaultPhaseTiers:
    """Each phase maps to a tier; resolution returns that tier's concrete model."""

    def test_phase_tier_map_is_the_redesigned_set(self) -> None:
        assert phase_models() == {
            "planning": "frontier",
            "debugging": "frontier",
            "reviewing": "frontier",
            "architectural_review": "frontier",
            "coding": "balanced",
            "retro": "balanced",
            "testing": "balanced",
            "shipping": "balanced",
            "coordinating": "balanced",
            "requesting_review": "cheap",
            "ticket_assessing": "cheap",
            "docs_refresh": "cheap",
        }


# Every known phase as it resolves today: only the shape of the per-phase settings may change, never this table.
_PHASE_CHOICES: dict[str, tuple[str, str | None]] = {
    "planning": ("frontier", None),
    "debugging": ("frontier", None),
    "reviewing": ("frontier", AgentHarness.CLAUDE_SDK.value),
    "architectural_review": ("frontier", None),
    "coding": ("balanced", None),
    "testing": ("balanced", AgentHarness.CLAUDE_SDK.value),
    "shipping": ("balanced", None),
    "requesting_review": ("cheap", AgentHarness.CLAUDE_SDK.value),
    "ticket_assessing": ("cheap", None),
    "docs_refresh": ("cheap", None),
}


class TestEveryPhaseResolution:
    @pytest.fixture(autouse=True)
    def _distinct_tiers(self, control_store: ControlStore) -> None:
        control_store.set_settings(
            {"agent_tier_models": DISTINCT_TIER_MODELS, "agent_tier_effort": DISTINCT_TIER_EFFORT}
        )

    @pytest.mark.parametrize("configured", [AgentHarness.CLAUDE_SDK.value, AgentHarness.PYDANTIC_AI.value])
    @pytest.mark.parametrize("phase", sorted(KNOWN_PHASES))
    def test_every_known_phase_keeps_its_model_effort_and_harness(self, phase: str, configured: str) -> None:
        tier, pinned = _PHASE_CHOICES.get(phase, (DEFAULT_TIER, None))
        harness = resolve_phase_harness(configured, phase)

        resolved = (resolve_spawn_model(phase, skills=[]), resolve_spawn_effort(phase, harness=harness), harness)

        assert resolved == (DISTINCT_TIER_MODELS[tier], DISTINCT_TIER_EFFORT[tier], pinned or configured)

    def test_every_phase_the_shipped_choices_name_is_a_known_phase(self) -> None:
        assert set(phase_models()) | set(phase_harness_defaults()) <= KNOWN_PHASES


class TestSingleSourceProof:
    """Overriding tier_models()["frontier"] flows to BOTH production and eval.

    The CORE proof: a single ``agent_tier_models`` override changes the model a
    planning-phase production spawn AND a frontier-tier eval resolution land on —
    no concrete id anywhere else.
    """

    _SENTINEL = "sentinel-frontier-9"

    def _cfg(self, control_store: ControlStore) -> None:
        control_store.set_settings({"agent_tier_models": {"frontier": self._SENTINEL}})

    def test_production_planning_spawn_follows_override(self, control_store: ControlStore) -> None:
        self._cfg(control_store)
        assert resolve_spawn_model("planning", skills=[]) == self._SENTINEL

    def test_frontier_tier_resolution_follows_override(self, control_store: ControlStore) -> None:
        self._cfg(control_store)
        assert resolve_tier("frontier") == self._SENTINEL


class TestResolveSpawnModel:
    """`resolve_spawn_model(phase, *, skills)` — most-capable-wins floor merge.

    The phase model (concrete id) merged with the per-skill
    ``agent_skill_models`` floors. A floor only RAISES capability (tier-ranked,
    order-independent) and is compared in tier space.
    """

    def test_no_skill_floors_equals_phase_model(self, control_store: ControlStore) -> None:
        control_store.set_settings(
            {"agent_tier_models": DISTINCT_TIER_MODELS, "agent_stage_models": {"reviewing": {"model": "balanced"}}}
        )
        assert resolve_spawn_model("reviewing", skills=[]) == DISTINCT_TIER_MODELS["balanced"]

    def test_skill_floor_raises_above_phase_model(self, control_store: ControlStore) -> None:
        control_store.set_settings(
            {
                "agent_tier_models": DISTINCT_TIER_MODELS,
                "agent_stage_models": {"requesting_review": {"model": "cheap"}},
                "agent_skill_models": {"code-review": [{"floor": "frontier"}]},
            }
        )
        # cheap phase floor + a frontier skill floor → frontier model (most capable wins).
        assert resolve_spawn_model("requesting_review", skills=["code-review"]) == DISTINCT_TIER_MODELS["frontier"]

    def test_skill_floor_below_phase_does_not_downgrade(self, control_store: ControlStore) -> None:
        control_store.set_settings(
            {
                "agent_tier_models": DISTINCT_TIER_MODELS,
                "agent_stage_models": {"planning": {"model": "frontier"}},
                "agent_skill_models": {"code-review": [{"floor": "cheap"}]},
            }
        )
        # A weaker skill floor never downgrades the stronger phase model.
        assert resolve_spawn_model("planning", skills=["code-review"]) == DISTINCT_TIER_MODELS["frontier"]

    def test_floor_merge_is_order_independent(self, control_store: ControlStore) -> None:
        control_store.set_settings(
            {
                "agent_tier_models": DISTINCT_TIER_MODELS,
                "agent_stage_models": {"requesting_review": {"model": "cheap"}},
                "agent_skill_models": {
                    "a": [{"floor": "cheap"}],
                    "b": [{"floor": "frontier"}],
                    "c": [{"floor": "balanced"}],
                },
            }
        )
        # Most-capable floor wins regardless of skill order.
        assert resolve_spawn_model("requesting_review", skills=["a", "b", "c"]) == DISTINCT_TIER_MODELS["frontier"]
        assert resolve_spawn_model("requesting_review", skills=["c", "b", "a"]) == DISTINCT_TIER_MODELS["frontier"]

    def test_skill_not_in_skill_models_contributes_nothing(self, control_store: ControlStore) -> None:
        control_store.set_settings(
            {
                "agent_tier_models": DISTINCT_TIER_MODELS,
                "agent_stage_models": {"requesting_review": {"model": "cheap"}},
                "agent_skill_models": {"code-review": [{"floor": "frontier"}]},
            }
        )
        # A loaded skill with no floor entry does not raise capability.
        assert resolve_spawn_model("requesting_review", skills=["unlisted-skill"]) == DISTINCT_TIER_MODELS["cheap"]

    def test_sentinel_skill_floor_contributes_nothing(self, control_store: ControlStore) -> None:
        control_store.set_settings(
            {
                "agent_tier_models": DISTINCT_TIER_MODELS,
                "agent_stage_models": {"requesting_review": {"model": "cheap"}},
                "agent_skill_models": {"code-review": []},
            }
        )
        # An inherit-sentinel floor is a no-op; the phase model stands.
        assert resolve_spawn_model("requesting_review", skills=["code-review"]) == DISTINCT_TIER_MODELS["cheap"]


class TestFallbackNeverRepeatsTheSpawnModel:
    def test_a_balanced_tier_on_the_frontier_model_gives_the_frontier_no_fallback(
        self, control_store: ControlStore
    ) -> None:
        control_store.set_settings({"agent_tier_models": {"balanced": tier_models()["frontier"]}})
        assert resolve_fallback_model(tier_models()["frontier"]) is None


class TestConcreteDefaultModels:
    """Every default phase and spawn resolves through the shipped tier catalog."""

    def test_absent_config_spawn_model_uses_shipped_models(self) -> None:
        for phase in (*phase_models(), "scoping"):
            resolved = resolve_spawn_model(phase, skills=[])
            assert resolved in tier_models().values()

    def test_default_honesty_model_is_the_frontier_tier(self) -> None:
        from teatree.config.agent_spawn import AgentConfig

        assert AgentConfig().honesty_model == "frontier"


class TestReasoningLevers:
    """Which levers a model takes: every named model both, a Haiku before 5.5 neither."""

    _BOTH = ReasoningLevers(thinking=True, effort=True)
    _NEITHER = ReasoningLevers(thinking=False, effort=False)

    @pytest.mark.parametrize("tier", ["frontier", "balanced", "cheap"])
    def test_every_shipped_tier_model_takes_both_levers(self, tier: str) -> None:
        assert reasoning_levers(tier_models()[tier]) == self._BOTH

    @pytest.mark.parametrize(
        ("model", "takes_both"),
        [
            ("claude-haiku-5-5", True),
            ("claude-haiku-4-5", False),
            ("claude-haiku-4-5-20251001", False),
            ("claude-3-5-haiku-20241022", False),
        ],
    )
    def test_only_a_haiku_before_5_5_takes_neither_lever(self, model: str, *, takes_both: bool) -> None:
        assert reasoning_levers(model) == (self._BOTH if takes_both else self._NEITHER)

    def test_an_unrecognised_model_takes_both_levers(self) -> None:
        assert reasoning_levers("claude-some-future-model-9") == self._BOTH

    @pytest.mark.parametrize("model", [None, ""])
    def test_the_backend_default_model_keeps_its_effort_but_gets_no_thinking_pin(self, model: str | None) -> None:
        assert reasoning_levers(model) == ReasoningLevers(thinking=False, effort=True)


class TestTierEffortConstantIsSingleSource:
    """:data:`tier_effort()` is the only place per-tier reasoning effort lives."""

    def test_every_tier_carries_xhigh_effort_so_none_inherits_the_cli_default(self) -> None:
        assert tier_effort() == {"frontier": "xhigh", "balanced": "xhigh", "cheap": "xhigh"}

    def test_coding_stays_xhigh(self) -> None:
        assert resolve_spawn_effort("coding") == "xhigh"

    def test_resolve_tier_effort_reads_the_constant(self) -> None:
        for tier, effort in tier_effort().items():
            assert resolve_tier_effort(tier) == effort

    def test_unknown_tier_has_no_effort(self) -> None:
        # Unlike resolve_tier (which passes an id through), an unknown tier here is
        # None — a concrete model id is not a known effort tier, so emit no effort.
        assert resolve_tier_effort(tier_models()["frontier"]) is None

    def test_config_overrides_a_tier_effort(self, control_store: ControlStore) -> None:
        control_store.set_settings({"agent_tier_effort": {"balanced": "max"}})
        assert resolve_tier_effort("balanced") == "max"
        # An un-overridden tier still reads the shipped default.
        assert resolve_tier_effort("frontier") == tier_effort()["frontier"]

    def test_invalid_override_value_dropped_falls_back_to_default(self, control_store: ControlStore) -> None:
        control_store.set_settings({"agent_tier_effort": {"frontier": "bogus"}})
        # An off-scale override is dropped at parse, so the shipped default stands.
        assert resolve_tier_effort("frontier") == tier_effort()["frontier"]


class TestResolveSpawnEffort:
    """`resolve_spawn_effort(phase)` maps a phase to its tier's effort."""

    @pytest.fixture(autouse=True)
    def _distinct_tier_effort(self, control_store: ControlStore) -> None:
        control_store.set_settings({"agent_tier_effort": DISTINCT_TIER_EFFORT})

    @pytest.mark.parametrize("phase", ["planning", "debugging", "reviewing", "architectural_review"])
    def test_frontier_phases_resolve_to_frontier_effort(self, phase: str) -> None:
        assert resolve_spawn_effort(phase) == DISTINCT_TIER_EFFORT["frontier"]

    @pytest.mark.parametrize("phase", ["coding", "retro", "testing", "shipping", "coordinating"])
    def test_balanced_phases_resolve_to_balanced_effort(self, phase: str) -> None:
        assert resolve_spawn_effort(phase) == DISTINCT_TIER_EFFORT["balanced"]

    @pytest.mark.parametrize("phase", ["requesting_review", "ticket_assessing", "docs_refresh"])
    def test_cheap_phases_resolve_to_the_cheap_tier_effort(self, phase: str) -> None:
        assert resolve_spawn_effort(phase) == DISTINCT_TIER_EFFORT["cheap"]

    def test_unknown_phase_uses_default_tier_effort(self) -> None:
        # An unmapped phase falls back to DEFAULT_TIER (balanced) for effort too.
        assert resolve_spawn_effort("scoping") == DISTINCT_TIER_EFFORT[DEFAULT_TIER]

    def test_phase_models_override_moves_effort_in_lockstep(self, control_store: ControlStore) -> None:
        control_store.set_settings({"agent_stage_models": {"reviewing": {"model": "cheap"}}})
        assert resolve_spawn_effort("reviewing") == DISTINCT_TIER_EFFORT["cheap"]

    def test_phase_models_override_raises_effort(self, control_store: ControlStore) -> None:
        control_store.set_settings({"agent_stage_models": {"requesting_review": {"model": "frontier"}}})
        assert resolve_spawn_effort("requesting_review") == DISTINCT_TIER_EFFORT["frontier"]

    def test_concrete_model_id_override_has_no_effort(self, control_store: ControlStore) -> None:
        # A phase pinned to a concrete model id (not a tier) is not a known effort
        # tier, so no effort is pinned.
        control_store.set_settings({"agent_stage_models": {"coding": {"model": "some-pinned-model-id"}}})
        assert resolve_spawn_effort("coding") is None

    @pytest.mark.parametrize("sentinel", ["", "   ", "default", "inherit"])
    def test_sentinel_override_has_no_effort(self, sentinel: str, control_store: ControlStore) -> None:
        control_store.set_settings({"agent_stage_models": {"testing": {"model": sentinel}}})
        assert resolve_spawn_effort("testing") is None

    def test_tier_effort_override_flows_through_phase(self, control_store: ControlStore) -> None:
        # The single-source proof for effort: an agent_tier_effort override changes
        # the effort a phase resolves to, with no per-phase effort literal anywhere.
        control_store.set_settings({"agent_tier_effort": {"balanced": "max"}})
        assert resolve_spawn_effort("testing") == "max"


class TestHarnessScopedEffort:
    """Effort resolution is scoped to the ACTIVE harness.

    ``tier_models()`` is harness-INDEPENDENT by design (both backends target the
    same concrete model catalog); ``tier_effort()`` resolution is genuinely
    harness-scoped because the two harnesses' effort vocabularies differ
    (``claude_sdk`` has ``max``, ``pydantic_ai`` does not — see
    :data:`HARNESS_EFFORT_SCALE`).
    """

    def test_harness_effort_scale_has_an_entry_per_agent_harness(self) -> None:
        assert set(HARNESS_EFFORT_SCALE) == set(AgentHarness)

    def test_claude_sdk_scale_matches_the_shared_effort_scale(self) -> None:
        from teatree.config.agent_spawn import EFFORT_SCALE

        assert HARNESS_EFFORT_SCALE[AgentHarness.CLAUDE_SDK] == EFFORT_SCALE

    def test_pydantic_ai_scale_has_no_max_rung(self) -> None:
        assert "max" not in HARNESS_EFFORT_SCALE[AgentHarness.PYDANTIC_AI]

    def test_shipped_defaults_are_valid_on_both_harnesses(self) -> None:
        # The no-op guarantee: the shipped xhigh values never get dropped
        # by the harness-scale check on either harness.
        for harness in AgentHarness:
            for tier, effort in tier_effort().items():
                assert resolve_tier_effort(tier, harness=harness) == effort

    def test_claude_sdk_accepts_a_max_override(self, control_store: ControlStore) -> None:
        control_store.set_settings({"agent_tier_effort": {"frontier": "max"}})
        assert resolve_tier_effort("frontier", harness=AgentHarness.CLAUDE_SDK) == "max"

    def test_pydantic_ai_drops_a_max_override_and_falls_back_to_default(self, control_store: ControlStore) -> None:
        control_store.set_settings({"agent_tier_effort": {"frontier": "max"}})
        assert resolve_tier_effort("frontier", harness=AgentHarness.PYDANTIC_AI) == tier_effort()["frontier"]

    def test_pydantic_ai_accepts_an_override_within_the_shared_vocabulary(self, control_store: ControlStore) -> None:
        # "low" is in EFFORT_SCALE (so the config-time parser in config/agent_spawn.py
        # accepts it) AND in pydantic_ai's HARNESS_EFFORT_SCALE, so it passes
        # straight through — the harness-scale check only narrows, never widens
        # what an operator can already configure.
        control_store.set_settings({"agent_tier_effort": {"balanced": "low"}})
        assert resolve_tier_effort("balanced", harness=AgentHarness.PYDANTIC_AI) == "low"

    def test_resolve_spawn_effort_threads_the_harness_through(self, control_store: ControlStore) -> None:
        control_store.set_settings({"agent_tier_effort": {"frontier": "max"}})
        assert resolve_spawn_effort("planning", harness=AgentHarness.CLAUDE_SDK) == "max"
        assert resolve_spawn_effort("planning", harness=AgentHarness.PYDANTIC_AI) == tier_effort()["frontier"]


class TestHarnessScopedEffortDefaultHarness(TestCase):
    """The default ``harness=None`` reads the DB-home ``agent_harness`` setting."""

    @pytest.fixture(autouse=True)
    def _isolate(self, monkeypatch: pytest.MonkeyPatch, control_store: ControlStore) -> None:
        monkeypatch.delenv("T3_AGENT_HARNESS", raising=False)
        control_store.set_settings({"agent_tier_effort": {"frontier": "max"}})

    def test_defaults_to_the_resolved_agent_harness_setting(self) -> None:
        ConfigSetting.objects.set_value("agent_harness", "pydantic_ai")
        # No explicit harness= passed: resolves via get_effective_settings(),
        # which now reads the stored pydantic_ai setting — "max" is dropped.
        assert resolve_tier_effort("frontier") == tier_effort()["frontier"]

        ConfigSetting.objects.set_value("agent_harness", "claude_sdk")
        # Same override, claude_sdk harness: "max" is on-scale, passes through.
        assert resolve_tier_effort("frontier") == "max"


class TestPydanticAiTierModels:
    """:func:`pydantic_ai_tier_models` — operator-supplied, SEPARATE from :func:`tier_models`."""

    def test_ships_empty_so_no_third_party_catalog_is_assumed(self) -> None:
        # teatree carries no opinion about another provider's model ids.
        assert pydantic_ai_tier_models() == {}

    def test_an_unconfigured_tier_fails_loud_rather_than_fabricating_an_id(self) -> None:
        with pytest.raises(UnconfiguredOpenAICompatibleModelError, match="openai_compatible_model"):
            _resolve_pydantic_ai_tier("frontier")

    def test_config_supplies_a_pydantic_ai_tier(self, control_store: ControlStore) -> None:
        control_store.set_settings({"agent_pydantic_ai_tier_models": {"frontier": "vendor/other-model"}})
        assert _resolve_pydantic_ai_tier("frontier") == "vendor/other-model"

    def test_unknown_tier_falls_back_to_the_configured_default_tier(self, control_store: ControlStore) -> None:
        # NEVER passed through as a bare tier name — the endpoint would reject it.
        control_store.set_settings({"agent_pydantic_ai_tier_models": {DEFAULT_TIER: "vendor/default-model"}})
        assert _resolve_pydantic_ai_tier("nonsense") == "vendor/default-model"

    def test_pydantic_ai_override_does_not_leak_into_claude_tier_models(self, control_store: ControlStore) -> None:
        # The two catalogs are independent: supplying the OpenAI-compatible table never
        # touches the claude_sdk tier_models() resolution.
        control_store.set_settings({"agent_pydantic_ai_tier_models": {"frontier": "vendor/other-model"}})
        assert resolve_tier("frontier") == tier_models()["frontier"]


class TestResolvePydanticAiModel:
    """:func:`resolve_pydantic_ai_model` — THE dash-form id normalisation."""

    @pytest.mark.parametrize("claude_id", list(tier_models().values()))
    def test_a_claude_dash_form_default_maps_to_the_configured_model(self, claude_id: str) -> None:
        # The bug: options.model is a teatree-abstract-tier default in Claude
        # dash-form, which the endpoint does not carry. It must NOT be sent verbatim.
        resolved = resolve_pydantic_ai_model(claude_id, configured_model="vendor/some-model")
        assert resolved == "vendor/some-model"
        assert resolved != claude_id

    def test_none_maps_to_the_configured_model(self) -> None:
        assert resolve_pydantic_ai_model(None, configured_model="vendor/some-model") == "vendor/some-model"

    def test_each_claude_tier_maps_to_its_pydantic_tier_handle(self, control_store: ControlStore) -> None:
        # Tier-faithful: a per-tier handle override is honoured because the Claude
        # id is normalised back to its abstract tier first.
        control_store.set_settings(
            {"agent_pydantic_ai_tier_models": {"frontier": "vendor/hard", "balanced": "vendor/mundane"}}
        )
        assert resolve_pydantic_ai_model(tier_models()["frontier"], tier="frontier") == "vendor/hard"
        assert resolve_pydantic_ai_model(tier_models()["balanced"], tier="balanced") == "vendor/mundane"

    def test_shipped_cheap_tier_keeps_its_pydantic_handle(self, control_store: ControlStore) -> None:
        control_store.set_settings(
            {"agent_pydantic_ai_tier_models": {"cheap": "vendor/cheap", "balanced": "vendor/balanced"}}
        )
        assert resolve_pydantic_ai_model(tier_models()["cheap"], tier="cheap") == "vendor/cheap"

    @pytest.mark.parametrize(
        "backend_native_id",
        ["deepseek/deepseek-v4-pro", "anthropic/claude-opus-4.8", "vendor/some-model", "qwen/qwen3.6-plus"],
    )
    def test_an_explicit_backend_native_pin_passes_through_unchanged(self, backend_native_id: str) -> None:
        # A provider-prefixed id is an explicit operator pin in the OpenAI-compatible backend's own
        # namespace — never remapped to the router handle.
        assert resolve_pydantic_ai_model(backend_native_id) == backend_native_id

    def test_configured_model_replaces_the_per_tier_entry(self) -> None:
        # The whole-lane ``openai_compatible_model`` setting: when the id normalises
        # UP, the config/overlay value wins over the per-tier table.
        assert resolve_pydantic_ai_model(None, configured_model="vendor/other-model") == "vendor/other-model"
        assert (
            resolve_pydantic_ai_model("claude-opus-4-8", configured_model="vendor/other-model") == "vendor/other-model"
        )

    def test_configured_model_does_not_touch_an_explicit_provider_native_pin(self) -> None:
        # An explicit provider-prefixed pin is authoritative — the whole-lane model
        # applies ONLY to the normalise-up branch.
        assert (
            resolve_pydantic_ai_model("deepseek/deepseek-v4-pro", configured_model="vendor/other-model")
            == "deepseek/deepseek-v4-pro"
        )

    def test_no_configured_model_and_no_tier_entry_fails_loud(self) -> None:
        with pytest.raises(UnconfiguredOpenAICompatibleModelError):
            resolve_pydantic_ai_model(None, configured_model=None)


class TestResolvePhaseHarness:
    """:func:`resolve_phase_harness` — the cheap-model verifier pin (plan §4 guardrail #2)."""

    def test_verification_phases_are_pinned_to_claude_sdk(self) -> None:
        assert phase_harness_defaults() == dict.fromkeys(VERIFICATION_PHASES, AgentHarness.CLAUDE_SDK)

    def test_reviewing_and_testing_are_pinned_to_claude_sdk(self) -> None:
        assert resolve_phase_harness(AgentHarness.PYDANTIC_AI, "reviewing") == AgentHarness.CLAUDE_SDK
        assert resolve_phase_harness(AgentHarness.PYDANTIC_AI, "testing") == AgentHarness.CLAUDE_SDK

    def test_requesting_review_is_pinned_to_claude_sdk(self) -> None:
        assert resolve_phase_harness(AgentHarness.PYDANTIC_AI, "requesting_review") == AgentHarness.CLAUDE_SDK

    @pytest.mark.parametrize("phase", sorted(VERIFICATION_PHASES))
    def test_a_verification_phase_forces_claude_sdk_even_when_pydantic_ai_configured(self, phase: str) -> None:
        # The MAKER may run a cheap open-source model via pydantic_ai; the checker stays on Claude.
        assert resolve_phase_harness(AgentHarness.PYDANTIC_AI, phase) == AgentHarness.CLAUDE_SDK

    @pytest.mark.parametrize("phase", ["coding", "planning", "debugging", "shipping"])
    def test_a_maker_phase_uses_the_configured_harness(self, phase: str) -> None:
        assert resolve_phase_harness(AgentHarness.PYDANTIC_AI, phase) == AgentHarness.PYDANTIC_AI
        assert resolve_phase_harness(AgentHarness.CLAUDE_SDK, phase) == AgentHarness.CLAUDE_SDK

    def test_absent_phase_uses_the_configured_harness(self) -> None:
        assert resolve_phase_harness(AgentHarness.PYDANTIC_AI, None) == AgentHarness.PYDANTIC_AI

    def test_a_verification_phase_never_overrides_a_claude_sdk_config(self) -> None:
        # The pin only ever forces claude_sdk — it never flips a maker onto pydantic.
        for phase in VERIFICATION_PHASES:
            assert resolve_phase_harness(AgentHarness.CLAUDE_SDK, phase) == AgentHarness.CLAUDE_SDK


class TestResolvePhaseHarnessOverride:
    """The ``agent_stage_models`` harness override over the shipped verification pin (§3a #3)."""

    def test_empty_override_is_byte_identical_to_the_shipped_pin(self, control_store: ControlStore) -> None:
        # An unrelated key present, no agent_stage_models → the shipped default
        # stands: a verification phase still forces claude_sdk.
        control_store.set_settings({"agent_honesty_model": "haiku"})
        assert resolve_phase_harness(AgentHarness.PYDANTIC_AI, "reviewing") == AgentHarness.CLAUDE_SDK

    def test_a_db_row_flips_a_verification_pin_onto_pydantic_ai(self, control_store: ControlStore) -> None:
        # The whole point: a full swap of the checker onto pydantic_ai is one DB
        # row, not a code edit — reviewing is no longer forced onto claude_sdk.
        control_store.set_settings({"agent_stage_models": {"reviewing": {"harness": "pydantic_ai"}}})
        assert resolve_phase_harness(AgentHarness.PYDANTIC_AI, "reviewing") == AgentHarness.PYDANTIC_AI

    def test_an_unpin_sentinel_drops_a_verification_phase_back_to_configured(self, control_store: ControlStore) -> None:
        # An explicit "" unpins the phase: it follows the configured harness even
        # though the shipped default would pin it to claude_sdk.
        control_store.set_settings({"agent_stage_models": {"testing": {"harness": ""}}})
        assert resolve_phase_harness(AgentHarness.PYDANTIC_AI, "testing") == AgentHarness.PYDANTIC_AI

    def test_an_override_can_pin_a_maker_phase(self, control_store: ControlStore) -> None:
        # A non-verification phase gains a pin it did not have before.
        control_store.set_settings({"agent_stage_models": {"coding": {"harness": "claude_sdk"}}})
        assert resolve_phase_harness(AgentHarness.PYDANTIC_AI, "coding") == AgentHarness.CLAUDE_SDK

    def test_a_malformed_override_is_ignored_and_the_default_stands(self, control_store: ControlStore) -> None:
        # A value naming no known harness is dropped at parse time, so the phase
        # falls back to the shipped verification pin — never a silent bad value.
        control_store.set_settings({"agent_stage_models": {"reviewing": {"harness": "gpt-sdk"}}})
        assert resolve_phase_harness(AgentHarness.PYDANTIC_AI, "reviewing") == AgentHarness.CLAUDE_SDK


def test_agent_table_defaults_have_one_literal_home() -> None:
    source = Path(__file__).resolve().parents[2] / "src/teatree/agents/model_tiering.py"
    tree = ast.parse(source.read_text())
    names = {"TIER_MODELS", "TIER_EFFORT", "DEFAULT_PHASE_MODELS", "PHASE_HARNESS", "PYDANTIC_AI_TIER_MODELS"}
    assignments = [
        node
        for node in tree.body
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id in names
    ]
    assert assignments == []
    keys = (
        "agent_tier_models",
        "agent_tier_effort",
        "agent_stage_models",
        "agent_pydantic_ai_tier_models",
    )
    assert all(isinstance(COLD_SETTINGS[key].default, dict) for key in keys)


def test_effective_default_of_the_agent_tables_is_the_full_map() -> None:
    assert effective_default("agent_tier_models") == tier_models()
    assert effective_default("agent_tier_effort") == tier_effort()
    assert effective_default("agent_stage_models") == COLD_SETTINGS["agent_stage_models"].default
    assert effective_default("agent_pydantic_ai_tier_models") == pydantic_ai_tier_models()


class TestEveryRouteTakesItsModelFromTheSamePhaseDecision:
    def test_the_phase_picks_the_tier_and_each_route_serves_the_tier_it_maps_to(
        self, control_store: ControlStore
    ) -> None:
        control_store.set_settings(
            {
                "agent_stage_models": {
                    "planning": {"model": "frontier"},
                    "reviewing": {"model": "frontier"},
                    "coding": {"model": "balanced"},
                },
                "agent_tier_models": {"frontier": "claude-opus-5-5", "balanced": "claude-sonnet-5-5"},
                "agent_pydantic_ai_tier_models": {"frontier": "gpt-6.1-sol", "balanced": "gpt-6-luna"},
            }
        )

        for phase, claude, openai in (
            ("planning", "claude-opus-5-5", "gpt-6.1-sol"),
            ("reviewing", "claude-opus-5-5", "gpt-6.1-sol"),
            ("coding", "claude-sonnet-5-5", "gpt-6-luna"),
        ):
            chosen = resolve_spawn_model(phase, skills=())
            assert chosen == claude
            assert resolve_pydantic_ai_model(chosen) == openai
