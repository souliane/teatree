"""``AgentConfig`` resolution of the ``[agent]`` settings.

Each ``[agent]`` value is its own DB key in the ``ConfigSetting`` store
(``agent_honesty_model``, ``agent_skill_models``, …), read Django-free via
``teatree.config.cold_reader``. Tests seed the ``teatree_config_setting`` row into the
committed control store; a test that seeds nothing exercises the fail-to-defaults path (the
autouse ``_isolate_env`` fixture leaves the cold reader with no control database).
"""

import pytest

from teatree.config import AgentHarness, cold_reader
from teatree.config.agent_spawn import (
    EFFORT_SCALE,
    AgentConfig,
    AgentRouteCandidate,
    InvalidAgentConfigError,
    parse_effort,
    resolve_agent_config,
)
from teatree.config.control_database import URL_SETTING
from teatree.config.known_settings import ALL_KNOWN_CONFIG_SETTINGS
from teatree.config.write_validation import ConfigWriteError, validate_config_write
from tests._control_db_faults import UNREACHABLE_CONTROL_DB_URL
from tests._control_store import ControlStore


class TestEffortScale:
    def test_scale_is_the_strict_cli_scale(self) -> None:
        assert frozenset({"low", "medium", "high", "xhigh", "max"}) == EFFORT_SCALE

    def test_no_off_in_scale(self) -> None:
        assert "off" not in EFFORT_SCALE

    @pytest.mark.parametrize("value", ["low", "medium", "high", "xhigh", "max"])
    def test_parse_accepts_each_scale_value(self, value: str) -> None:
        assert parse_effort(value) == value

    def test_parse_is_case_and_whitespace_insensitive(self) -> None:
        assert parse_effort("  XHIGH ") == "xhigh"

    def test_parse_none_returns_none(self) -> None:
        assert parse_effort(None) is None

    @pytest.mark.parametrize("bogus", ["off", "ultra", "ultracode", "maximum", "none", ""])
    def test_parse_rejects_off_scale_value(self, bogus: str) -> None:
        with pytest.raises(ValueError, match="Invalid session effort"):
            parse_effort(bogus)


class TestAgentConfigDefaults:
    def test_default_is_empty_skill_models(self) -> None:
        assert AgentConfig().skill_models == {}

    def test_default_honesty_model_is_the_frontier_tier(self) -> None:
        # The escalation target defaults to the frontier tier, which resolves to the pinned Opus id
        # — requiring no operator opt-in; a stronger/different target is a one-line config edit.
        assert AgentConfig().honesty_model == "frontier"

    def test_absent_db_resolves_to_defaults(self) -> None:
        # No control database URL (the autouse fixture cleared it) → no cold-read → the
        # dataclass defaults stand, unchanged until a value is stored.
        assert resolve_agent_config() == AgentConfig()


class TestHonestyModelParse:
    """``agent_honesty_model`` parsing."""

    def test_honesty_model_parsed(self, control_store: ControlStore) -> None:
        control_store.set_setting("agent_honesty_model", "sonnet")
        assert resolve_agent_config().honesty_model == "sonnet"

    def test_honesty_model_normalised_through_inherit_path(self, control_store: ControlStore) -> None:
        control_store.set_setting("agent_honesty_model", "  opus  ")
        assert resolve_agent_config().honesty_model == "opus"

    def test_absent_honesty_model_defaults_to_the_frontier_tier(self, control_store: ControlStore) -> None:
        control_store.set_setting("agent_tier_effort", {"balanced": "high"})
        assert resolve_agent_config().honesty_model == "frontier"

    def test_sentinel_honesty_model_falls_back_to_the_frontier_tier(self, control_store: ControlStore) -> None:
        # An inherit-sentinel value normalises to None → falls back to a concrete
        # target (the frontier tier), never the sentinel (the escalation must route).
        control_store.set_setting("agent_honesty_model", "inherit")
        assert resolve_agent_config().honesty_model == "frontier"

    def test_unreachable_store_keeps_the_frontier_tier(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(URL_SETTING, UNREACHABLE_CONTROL_DB_URL)
        assert resolve_agent_config().honesty_model == "frontier"


class TestSkillModelsParse:
    def test_parsed_from_db_dict(self, control_store: ControlStore) -> None:
        control_store.set_setting(
            "agent_skill_models", {"code-review": [{"floor": "opus"}], "architecture-design": [{"floor": "haiku"}]}
        )
        assert resolve_agent_config().skill_models == {"code-review": "opus", "architecture-design": "haiku"}

    def test_inherit_sentinels_map_to_none(self, control_store: ControlStore) -> None:
        control_store.set_setting("agent_skill_models", {"a": [], "b": [], "c": [], "d": [{"floor": "haiku"}]})
        # Sentinels collapse to None (inherit); only a real floor survives.
        assert resolve_agent_config().skill_models == {"a": None, "b": None, "c": None, "d": "haiku"}

    def test_absent_skill_models_is_empty(self, control_store: ControlStore) -> None:
        control_store.set_setting("agent_honesty_model", "haiku")
        assert resolve_agent_config().skill_models == {}

    def test_non_dict_skill_models_falls_back_to_empty(self, control_store: ControlStore) -> None:
        control_store.set_setting("agent_skill_models", "oops")
        assert resolve_agent_config().skill_models == {}

    def test_scalar_skill_policy_is_rejected(self, control_store: ControlStore) -> None:
        control_store.set_setting("agent_skill_models", {"code-review": "opus"})
        with pytest.raises(InvalidAgentConfigError, match="must be a list"):
            resolve_agent_config()

    def test_ordered_route_candidates_are_typed_and_keep_order(self, control_store: ControlStore) -> None:
        control_store.set_setting(
            "agent_skill_models",
            {
                "t3:code": [
                    {
                        "harness": "codex_app_server",
                        "model": "gpt-5.6-codex",
                        "tier": "frontier",
                        "effort": "high",
                    },
                    {"harness": "claude_sdk", "model": "opus", "provider": "subscription_oauth"},
                ]
            },
        )

        assert resolve_agent_config().skill_models["t3:code"] == (
            AgentRouteCandidate("codex_app_server", "gpt-5.6-codex", tier="frontier", effort="high"),
            AgentRouteCandidate("claude_sdk", "opus", provider="subscription_oauth"),
        )

    def test_route_candidate_rejects_invalid_effort(self, control_store: ControlStore) -> None:
        control_store.set_setting(
            "agent_skill_models",
            {"code": [{"harness": "codex_app_server", "model": "gpt-5.6-sol", "effort": "turbo"}]},
        )

        with pytest.raises(ValueError, match=r"agent_skill_models.*code.*effort"):
            resolve_agent_config()

    def test_empty_route_list_is_legacy_inherit(self, control_store: ControlStore) -> None:
        control_store.set_setting("agent_skill_models", {"code": []})

        assert resolve_agent_config().skill_models == {"code": None}

    def test_malformed_route_candidate_fails_loud(self, control_store: ControlStore) -> None:
        control_store.set_setting("agent_skill_models", {"t3:code": [{"harness": "claude_sdk"}]})

        with pytest.raises(ValueError, match=r"agent_skill_models.*t3:code.*model"):
            resolve_agent_config()


class TestComposesWithPhaseModels:
    def test_agent_settings_coexist(self, control_store: ControlStore) -> None:
        # The user's real config shape: several agent keys stored side by side.
        control_store.set_setting("agent_honesty_model", "haiku")
        control_store.set_setting("agent_tier_effort", {"balanced": "xhigh"})
        control_store.set_setting("agent_skill_models", {"code-review": [{"floor": "opus"}]})
        resolved = resolve_agent_config()
        assert resolved.honesty_model == "haiku"
        assert resolved.tier_effort == {"balanced": "xhigh"}
        assert resolved.skill_models == {"code-review": "opus"}


class TestTierModelsParse:
    """``agent_tier_models`` override parsing — the model-constant escape hatch."""

    def test_parsed_from_db_dict(self, control_store: ControlStore) -> None:
        # Sentinel override values (not real model ids) — the parser accepts any
        # string, so the test proves parsing without baking a concrete model id.
        control_store.set_setting("agent_tier_models", {"frontier": "sentinel-frontier", "cheap": "sentinel-cheap"})
        assert resolve_agent_config().tier_models == {"frontier": "sentinel-frontier", "cheap": "sentinel-cheap"}

    def test_whitespace_stripped(self, control_store: ControlStore) -> None:
        control_store.set_setting("agent_tier_models", {"frontier": "  sentinel-frontier  "})
        assert resolve_agent_config().tier_models == {"frontier": "sentinel-frontier"}

    def test_blank_and_non_string_values_skipped(self, control_store: ControlStore) -> None:
        control_store.set_setting("agent_tier_models", {"frontier": "", "balanced": "ok", "cheap": 5})
        # A blank value and a non-string value are tolerated and skipped (matches
        # skill_models tolerance); only the real override survives.
        assert resolve_agent_config().tier_models == {"balanced": "ok"}

    def test_absent_tier_models_is_empty(self, control_store: ControlStore) -> None:
        control_store.set_setting("agent_honesty_model", "haiku")
        assert resolve_agent_config().tier_models == {}

    def test_non_dict_tier_models_falls_back_to_empty(self, control_store: ControlStore) -> None:
        control_store.set_setting("agent_tier_models", "oops")
        assert resolve_agent_config().tier_models == {}

    def test_default_config_has_empty_tier_models(self) -> None:
        assert AgentConfig().tier_models == {}


class TestTierEffortParse:
    """``agent_tier_effort`` override parsing — the per-tier reasoning-effort dial."""

    def test_parsed_from_db_dict(self, control_store: ControlStore) -> None:
        control_store.set_setting("agent_tier_effort", {"frontier": "max", "balanced": "xhigh"})
        assert resolve_agent_config().tier_effort == {"frontier": "max", "balanced": "xhigh"}

    def test_case_and_whitespace_normalised(self, control_store: ControlStore) -> None:
        # Mirrors ``parse_effort`` normalisation (lower + strip) so the stored
        # override is always a canonical EFFORT_SCALE member.
        control_store.set_setting("agent_tier_effort", {"frontier": "  XHIGH  "})
        assert resolve_agent_config().tier_effort == {"frontier": "xhigh"}

    def test_off_scale_and_non_string_values_dropped(self, control_store: ControlStore) -> None:
        control_store.set_setting("agent_tier_effort", {"frontier": "off", "balanced": "high", "cheap": 5})
        # An off-scale value ("off") and a non-string value are dropped (matches
        # tier_models tolerance); only the valid scale value survives.
        assert resolve_agent_config().tier_effort == {"balanced": "high"}

    def test_absent_tier_effort_is_empty(self, control_store: ControlStore) -> None:
        control_store.set_setting("agent_honesty_model", "haiku")
        assert resolve_agent_config().tier_effort == {}

    def test_non_dict_tier_effort_falls_back_to_empty(self, control_store: ControlStore) -> None:
        control_store.set_setting("agent_tier_effort", "oops")
        assert resolve_agent_config().tier_effort == {}

    def test_default_config_has_empty_tier_effort(self) -> None:
        assert AgentConfig().tier_effort == {}


class TestRetiredPhaseFanout:
    """Old fan-out rows are inert after the per-phase knob was retired."""

    def test_bool_row_does_not_change_agent_config(self, control_store: ControlStore) -> None:
        control_store.set_setting("agent_phase_fanout", {"reviewer:reviewing": True, "author:planning": False})
        assert resolve_agent_config() == AgentConfig()

    def test_integer_row_does_not_change_agent_config(self, control_store: ControlStore) -> None:
        control_store.set_setting("agent_phase_fanout", {"author:planning": 5})
        assert resolve_agent_config() == AgentConfig()

    def test_out_of_bounds_integer_row_is_ignored(self, control_store: ControlStore) -> None:
        control_store.set_setting("agent_phase_fanout", {"author:planning": 9})
        assert resolve_agent_config() == AgentConfig()

    def test_absent_row_keeps_other_agent_settings(self, control_store: ControlStore) -> None:
        control_store.set_setting("agent_honesty_model", "haiku")
        assert resolve_agent_config().honesty_model == "haiku"

    def test_malformed_row_does_not_poison_config(self, control_store: ControlStore) -> None:
        control_store.set_setting("agent_phase_fanout", "oops")
        assert resolve_agent_config() == AgentConfig()

    def test_mixed_row_does_not_change_agent_config(self, control_store: ControlStore) -> None:
        control_store.set_setting("agent_phase_fanout", {"reviewer:reviewing": True, "author:planning": "nonsense"})
        assert resolve_agent_config() == AgentConfig()

    def test_retired_row_does_not_override_skill_models(self, control_store: ControlStore) -> None:
        control_store.set_setting("agent_honesty_model", "haiku")
        control_store.set_setting("agent_skill_models", {"code-review": [{"floor": "opus"}]})
        control_store.set_setting("agent_phase_fanout", {"reviewer:reviewing": True, "author:planning": 4})
        resolved = resolve_agent_config()
        assert resolved.honesty_model == "haiku"
        assert resolved.skill_models == {"code-review": "opus"}
        assert not hasattr(resolved, "phase_fanout")

    def test_retired_key_is_not_writable_or_exposed(self) -> None:
        assert "agent_phase_fanout" not in ALL_KNOWN_CONFIG_SETTINGS
        assert not hasattr(AgentConfig(), "phase_fanout")
        with pytest.raises(ConfigWriteError):
            validate_config_write("agent_phase_fanout", {"reviewer:reviewing": True})


class TestPhaseHarnessParse:
    """The ``agent_stage_models`` harness override parsing — the per-phase harness pin (§3a #3)."""

    def test_default_config_has_empty_phase_harness(self) -> None:
        assert AgentConfig().phase_harness == {}

    def test_named_harnesses_parsed_to_enum(self, control_store: ControlStore) -> None:
        control_store.set_setting(
            "agent_stage_models", {"reviewing": {"harness": "pydantic_ai"}, "coding": {"harness": "claude_sdk"}}
        )
        assert resolve_agent_config().phase_harness == {
            "reviewing": AgentHarness.PYDANTIC_AI,
            "coding": AgentHarness.CLAUDE_SDK,
        }

    @pytest.mark.parametrize("sentinel", ["", "default", "inherit"])
    def test_inherit_sentinel_is_an_explicit_unpin(self, control_store: ControlStore, sentinel: str) -> None:
        # A sentinel keeps the KEY (an explicit None) so the resolver can tell
        # "override to no-pin" apart from "no override at all".
        control_store.set_setting("agent_stage_models", {"reviewing": {"harness": sentinel}})
        resolved = resolve_agent_config().phase_harness
        assert resolved == {"reviewing": None}
        assert "reviewing" in resolved

    def test_case_and_whitespace_insensitive(self, control_store: ControlStore) -> None:
        control_store.set_setting("agent_stage_models", {"testing": {"harness": "  Pydantic_AI  "}})
        assert resolve_agent_config().phase_harness == {"testing": AgentHarness.PYDANTIC_AI}

    def test_malformed_and_non_string_values_skipped(self, control_store: ControlStore) -> None:
        control_store.set_setting(
            "agent_stage_models",
            {"reviewing": {"harness": "pydantic_ai"}, "coding": {"harness": "gpt-sdk"}, "testing": {"harness": 5}},
        )
        # A value naming no known harness ("gpt-sdk") and a non-string (5) are
        # tolerated and dropped; only the valid pin survives.
        assert resolve_agent_config().phase_harness == {"reviewing": AgentHarness.PYDANTIC_AI}

    def test_non_dict_falls_back_to_empty(self, control_store: ControlStore) -> None:
        control_store.set_setting("agent_stage_models", "oops")
        assert resolve_agent_config().phase_harness == {}

    def test_absent_phase_harness_is_empty(self, control_store: ControlStore) -> None:
        control_store.set_setting("agent_honesty_model", "haiku")
        assert resolve_agent_config().phase_harness == {}


class TestMalformedAndMissing:
    def test_unreachable_store_returns_defaults(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(URL_SETTING, UNREACHABLE_CONTROL_DB_URL)
        assert resolve_agent_config() == AgentConfig()

    def test_absent_keys_return_defaults(self, control_store: ControlStore) -> None:
        # An unrelated key present, none of the agent keys → defaults stand.
        control_store.set_setting("mode", "interactive")
        assert resolve_agent_config() == AgentConfig()


class TestEveryAgentKeyIsSettable:
    """Every ``[agent]`` key ``resolve_agent_config`` reads must be a known config setting.

    A key consumed by the resolver but absent from the registries is unreachable from
    ``config_setting set`` (and reads as an orphan row), so the setting exists only for
    whoever hand-writes SQL.
    """

    def test_resolver_reads_only_registered_keys(self, monkeypatch: pytest.MonkeyPatch) -> None:
        read_keys: list[str] = []

        def recorder(key: str, **_kwargs: object) -> None:
            read_keys.append(key)

        monkeypatch.setattr(cold_reader, "read_setting", recorder)
        resolve_agent_config()

        assert set(read_keys) - ALL_KNOWN_CONFIG_SETTINGS.keys() == set()
