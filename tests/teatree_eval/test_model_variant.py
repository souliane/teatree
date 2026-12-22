"""``model@effort`` variant parsing for the matrix / benchmark lanes."""

from typing import cast
from unittest.mock import patch

import pytest

from teatree.config.registries import COLD_SETTINGS
from teatree.eval.model_variant import (
    EFFORT_LEVELS,
    ModelVariant,
    ModelVariantError,
    parse_model_variant,
    parse_model_variants,
)
from tests._sonnet_only_tiers import sonnet_only_tiers


class TestParseModelVariant:
    @pytest.mark.parametrize("raw", ["opus", "opus@xhigh"])
    def test_unavailable_family_alias_is_rejected(self, raw: str) -> None:
        with sonnet_only_tiers(), pytest.raises(ModelVariantError, match="unavailable model alias 'opus'"):
            parse_model_variant(raw)

    def test_plain_model_has_no_effort(self) -> None:
        variant = parse_model_variant("claude-sonnet-5")
        assert variant == ModelVariant(model="claude-sonnet-5", effort=None)

    def test_model_at_effort_parses_both_parts(self) -> None:
        variant = parse_model_variant("claude-opus-4-8@xhigh")
        assert variant.model == "claude-opus-4-8"
        assert variant.effort == "xhigh"

    def test_surrounding_whitespace_is_stripped(self) -> None:
        variant = parse_model_variant("  claude-sonnet-5 @ medium ")
        assert variant == ModelVariant(model="claude-sonnet-5", effort="medium")

    def test_every_known_effort_level_is_accepted(self) -> None:
        for level in EFFORT_LEVELS:
            assert parse_model_variant(f"m@{level}").effort == level

    def test_unknown_effort_raises_with_known_levels_listed(self) -> None:
        with pytest.raises(ModelVariantError, match="unknown effort 'turbo'") as excinfo:
            parse_model_variant("claude-opus-4-8@turbo")
        for level in EFFORT_LEVELS:
            assert level in str(excinfo.value)

    def test_empty_model_raises(self) -> None:
        with pytest.raises(ModelVariantError, match="empty model"):
            parse_model_variant("@xhigh")

    def test_empty_effort_after_at_raises(self) -> None:
        with pytest.raises(ModelVariantError, match="unknown effort ''"):
            parse_model_variant("claude-sonnet-5@")


class TestVariantTag:
    def test_tag_round_trips_model_at_effort(self) -> None:
        tag = "claude-opus-4-8@xhigh"
        assert parse_model_variant(tag).tag == tag

    def test_tag_of_plain_model_is_the_model(self) -> None:
        assert parse_model_variant("claude-sonnet-5").tag == "claude-sonnet-5"


class TestParseModelVariants:
    def test_csv_parses_each_entry(self) -> None:
        variants = parse_model_variants("claude-opus-4-8@xhigh, claude-sonnet-5@medium, sonnet")
        assert [v.tag for v in variants] == [
            "claude-opus-4-8@xhigh",
            "claude-sonnet-5@medium",
            "sonnet",
        ]

    def test_blank_entries_are_dropped(self) -> None:
        assert parse_model_variants(" , ") == []

    def test_one_bad_entry_fails_the_whole_list(self) -> None:
        with pytest.raises(ModelVariantError):
            parse_model_variants("sonnet,opus@warp")

    def test_unavailable_family_alias_is_rejected_before_running(self) -> None:
        with sonnet_only_tiers(), pytest.raises(ModelVariantError, match="unavailable model alias 'opus'"):
            parse_model_variants("opus,sonnet")

    def test_catalog_mapped_family_alias_remains_available(self) -> None:
        defaults = cast("dict[str, str]", COLD_SETTINGS["agent_tier_models"].default)
        with patch.dict(defaults, {"frontier": "claude-opus-9-9"}):
            assert parse_model_variants("opus")[0].model == "opus"
