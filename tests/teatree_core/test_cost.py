"""Price math, cache multipliers, cycle boundaries, and report rendering."""

from datetime import date

import pytest

from teatree.agents.model_tiering import tier_models
from teatree.core.cost import (
    _MODEL_PRICES,
    ET_MODEL_MULTIPLIER,
    PRICE_TABLE,
    UNPRICED_TIER,
    AttemptUsage,
    CostBreakdown,
    CostReport,
    ModelPrice,
    compute_effective_tokens,
    cycle_start,
    price_for_model,
    price_table_cost_usd,
    project_month_end_usd,
    tier_of_model,
    tier_rank,
)
from teatree.llm.agent_models import CLAUDE_BALANCED, CLAUDE_CHEAP, CLAUDE_FRONTIER
from tests._control_store import ControlStore


class TestModelPrice:
    def test_input_output_priced_per_mtok(self) -> None:
        price = ModelPrice(input_per_mtok=5.0, output_per_mtok=25.0)
        # 1M input + 1M output = $5 + $25.
        assert price.cost(input_tokens=1_000_000, output_tokens=1_000_000) == pytest.approx(30.0)

    def test_cache_read_is_tenth_of_input(self) -> None:
        price = ModelPrice(input_per_mtok=5.0, output_per_mtok=25.0)
        assert price.cache_read_per_mtok == pytest.approx(0.5)
        assert price.cost(cache_read_tokens=1_000_000) == pytest.approx(0.5)

    def test_cache_write_is_one_and_quarter_of_input(self) -> None:
        price = ModelPrice(input_per_mtok=5.0, output_per_mtok=25.0)
        assert price.cache_write_per_mtok == pytest.approx(6.25)
        assert price.cost(cache_write_tokens=1_000_000) == pytest.approx(6.25)


class TestTierResolution:
    def test_short_names_map_to_tiers(self) -> None:
        assert price_for_model("opus").input_per_mtok == pytest.approx(5.0)
        assert price_for_model("sonnet").input_per_mtok == pytest.approx(3.0)
        assert price_for_model("haiku").input_per_mtok == pytest.approx(1.0)

    def test_dated_cli_model_id_maps_to_tier(self) -> None:
        assert tier_of_model("claude-opus-4-8[1m]") == "opus"
        assert tier_of_model("claude-sonnet-4-6") == "sonnet"
        assert tier_of_model("claude-haiku-4-5") == "haiku"

    def test_balanced_tier_model_maps_to_sonnet_price(self) -> None:
        assert tier_of_model(tier_models()["balanced"]) == "sonnet"
        assert price_for_model(tier_models()["balanced"]) == ModelPrice(
            input_per_mtok=2.0, output_per_mtok=10.0, cache_read_multiplier=0.05
        )

    def test_older_sonnet_id_keeps_historical_estimate(self) -> None:
        usage = AttemptUsage("claude-sonnet-4-6", None, 1_000_000, 1_000_000, 0, 0)
        assert price_table_cost_usd(usage) == pytest.approx(18.0)
        assert ModelPrice.known_for(usage.model) == ModelPrice(input_per_mtok=3.0, output_per_mtok=15.0)

    def test_opus_5_maps_to_opus_tier_and_price(self) -> None:
        # The frontier tier's model is now Opus 5; the substring-keyed lookup
        # resolves it to the ``opus`` tier (same $5/$25 sticker as the prior Opus
        # frontier entry) with no new PRICE_TABLE entry, and NOT to the unpriced
        # bucket.
        assert tier_of_model("claude-opus-5") == "opus"
        assert price_for_model("claude-opus-5").input_per_mtok == pytest.approx(5.0)
        assert price_for_model("claude-opus-5").output_per_mtok == pytest.approx(25.0)
        assert tier_rank("claude-opus-5") == tier_rank("frontier")

    def test_none_falls_back_to_conservative_reasoning_tier(self) -> None:
        # A ``None`` model inherited the user's own (uncaptured) default — priced
        # conservatively at the reasoning tier, NOT the unpriced bucket.
        assert tier_of_model(None) == "opus"

    def test_present_unknown_id_resolves_to_the_unpriced_bucket(self) -> None:
        # §3a #2: a PRESENT but unrecognised id (a swapped non-Claude model) no
        # longer silently masquerades as opus — it buckets honestly as unpriced.
        assert tier_of_model("some-future-model") == UNPRICED_TIER
        assert tier_of_model("gpt-9") == UNPRICED_TIER
        assert tier_of_model("deepseek/deepseek-v4-pro") == UNPRICED_TIER

    def test_unknown_family_is_unpriced(self) -> None:
        assert tier_of_model("unknown-family") == UNPRICED_TIER
        assert tier_of_model("claude-unknown-5") == UNPRICED_TIER


class TestExactModelRows:
    """A cited row prices an id whose tier is unpriced; an id with no row stays unpriced."""

    @pytest.mark.parametrize(
        ("model", "input_per_mtok", "output_per_mtok"),
        [("gpt-5.6-sol", 4.0, 20.0), ("gpt-6-luna", 0.10, 0.50), ("gpt-6.1-sol", 2.0, 10.0)],
    )
    def test_a_gpt_row_prices_the_model_and_costs_its_attempt(
        self, model: str, input_per_mtok: float, output_per_mtok: float
    ) -> None:
        usage = AttemptUsage(model, None, 1_000_000, 1_000_000, 0, 0)

        assert ModelPrice.known_for(model) == ModelPrice(input_per_mtok, output_per_mtok)
        assert price_table_cost_usd(usage) == pytest.approx(input_per_mtok + output_per_mtok)

    @pytest.mark.parametrize("model", ["claude-opus-5-5", "claude-opus-5-5[1m]", "claude-opus-5-5-2026-11-01"])
    def test_the_opus_5_5_row_prices_its_published_cache_read(self, model: str) -> None:
        price = ModelPrice.known_for(model)
        everything = AttemptUsage(model, None, 1_000_000, 1_000_000, 1_000_000, 1_000_000)

        assert price is not None
        assert (price.input_per_mtok, price.output_per_mtok) == (4.0, 20.0)
        assert (price.cache_read_per_mtok, price.cache_write_per_mtok) == pytest.approx((0.20, 5.0))
        assert price_table_cost_usd(everything) == pytest.approx(29.20)

    @pytest.mark.parametrize("model", [CLAUDE_FRONTIER, CLAUDE_BALANCED, CLAUDE_CHEAP])
    def test_every_claude_model_the_code_names_has_an_exact_row(self, model: str) -> None:
        assert model in _MODEL_PRICES

    def test_haiku_5_5_is_priced_at_its_rate_beyond_100k_tokens_the_higher_one(self) -> None:
        assert ModelPrice.known_for("claude-haiku-5-5") == ModelPrice(0.50, 2.50)

    def test_a_gpt_id_with_no_row_stays_unpriced(self) -> None:
        assert ModelPrice.known_for("gpt-9-unlisted") is None

    def test_a_dated_snapshot_of_a_priced_model_costs_at_that_models_row(self) -> None:
        snapshot = "gpt-6.1-sol-2026-11-01"

        assert ModelPrice.known_for(snapshot) == ModelPrice(2.0, 10.0)
        assert price_table_cost_usd(AttemptUsage(snapshot, None, 1_000_000, 1_000_000, 0, 0)) == pytest.approx(12.0)


class TestPriceEtParity:
    """The ET table mirrors the price table 1:1 — the direct index must never KeyError."""

    def test_et_multiplier_key_set_equals_price_table_key_set(self) -> None:
        # ``compute_effective_tokens`` indexes ET_MODEL_MULTIPLIER by
        # ``tier_of_model`` (a PRICE_TABLE key). A tier added to one dict but not
        # the other is a latent KeyError — this pin fails LOUDLY on that drift.
        assert set(ET_MODEL_MULTIPLIER) == set(PRICE_TABLE)


class TestUnpricedBucketAndOverrides:
    """The unpriced honest fallback + the ``cost_model_prices`` DB override (§3a #2)."""

    def test_unpriced_bucket_bills_at_the_conservative_opus_rate(self) -> None:
        # An unrecognised id is still billed conservatively (never understated),
        # but under its own bucket rather than silently as opus.
        assert price_for_model("some-future-model").input_per_mtok == pytest.approx(5.0)
        assert price_for_model("some-future-model").output_per_mtok == pytest.approx(25.0)
        assert PRICE_TABLE[UNPRICED_TIER].input_per_mtok == pytest.approx(5.0)

    def test_unknown_model_buckets_as_unpriced_not_opus(self) -> None:
        usages = [AttemptUsage("deepseek/deepseek-v4-pro", None, 1_000_000, 0, 0, 0)]
        breakdown = CostBreakdown.from_usages(usages)
        # The dollar figure buckets under 'unpriced', NOT folded into 'opus'.
        assert UNPRICED_TIER in breakdown.per_tier_usd
        assert "opus" not in breakdown.per_tier_usd

    def test_absent_override_keeps_the_conservative_fallback(self) -> None:
        # With no control database to read a cost_model_prices row from, a non-Claude id
        # keeps the conservative opus-rate fallback (public path — no override applied).
        assert price_table_cost_usd(AttemptUsage("deepseek/x", None, 1_000_000, 0, 0, 0)) == pytest.approx(5.0)

    def test_cost_model_prices_row_prices_a_swapped_model(self, control_store: ControlStore) -> None:
        # A configured price for a non-Claude model wins over the conservative
        # opus fallback: 1M input @ $0.50 + 1M output @ $1.50 = $2.00. Driven
        # entirely through the public pricing surface (override read internally).
        control_store.set_setting("cost_model_prices", {"deepseek/": {"input": 0.5, "output": 1.5}})
        usage = AttemptUsage("deepseek/deepseek-v4-pro", None, 1_000_000, 1_000_000, 0, 0)
        assert price_table_cost_usd(usage) == pytest.approx(2.0)
        # And the aggregation resolves the override once and applies it.
        assert CostBreakdown.from_usages([usage]).total_usd == pytest.approx(2.0)

    def test_malformed_override_entry_is_dropped(self, control_store: ControlStore) -> None:
        control_store.set_setting(
            "cost_model_prices",
            {"deepseek/": {"input": 0.5, "output": 1.5}, "bad/": {"input": "x"}, "worse/": "nope"},
        )
        # The well-formed entry applies; a malformed one never poisons the table —
        # a "bad/" model falls back to the conservative unpriced (opus) rate.
        assert price_table_cost_usd(AttemptUsage("deepseek/x", None, 1_000_000, 1_000_000, 0, 0)) == pytest.approx(2.0)
        assert price_table_cost_usd(AttemptUsage("bad/x", None, 1_000_000, 0, 0, 0)) == pytest.approx(5.0)


class TestTierRank:
    def test_abstract_tier_order_cheap_lt_balanced_lt_frontier(self) -> None:
        # The ordering is expressed in the ABSTRACT tiers.
        assert tier_rank("cheap") < tier_rank("balanced") < tier_rank("frontier")

    def test_capability_order_haiku_lt_sonnet_lt_opus(self) -> None:
        # The legacy short-names still rank consistently (family-mapped onto the
        # abstract tiers): haiku≡cheap, sonnet≡balanced, opus≡frontier.
        assert tier_rank("haiku") < tier_rank("sonnet") < tier_rank("opus")

    def test_family_and_abstract_tier_rank_identically(self) -> None:
        # A model FAMILY (old short-name or dated id) ranks identically to the
        # abstract tier it belongs to — the floor merge is tier-space consistent.
        assert tier_rank("opus") == tier_rank("frontier")
        assert tier_rank("sonnet") == tier_rank("balanced")
        assert tier_rank("haiku") == tier_rank("cheap")

    def test_dated_ids_rank_like_their_tier(self) -> None:
        assert tier_rank("claude-sonnet-4-6") == tier_rank("sonnet")
        assert tier_rank("claude-sonnet-5") == tier_rank("balanced")
        assert tier_rank("claude-opus-4-8") == tier_rank("frontier")
        assert tier_rank("claude-haiku-4-5") == tier_rank("cheap")

    def test_unknown_full_id_ranks_above_every_known_tier(self) -> None:
        unknown = tier_rank("claude-some-future-model")
        assert unknown > tier_rank("frontier")

    def test_none_ranks_as_default_reasoning_tier(self) -> None:
        # None = inherited default; ranked as the conservative reasoning tier so a
        # below-default floor never silently downgrades an inheriting phase.
        assert tier_rank(None) == tier_rank("opus")

    def test_empty_string_ranks_as_default_reasoning_tier(self) -> None:
        assert tier_rank("") == tier_rank("opus")


class TestEffectiveTokens:
    """GitHub's agentic-workflow ET formula: m*(1.0*I + 0.1*C + 4.0*O)."""

    def test_opus_multiplier_is_one(self) -> None:
        usage = AttemptUsage("opus", None, 1000, 100, 2000, 0)
        # 1.0 * (1000 + 0.1*2000 + 4*100) = 1.0 * 1600 = 1600.
        assert compute_effective_tokens(usage) == pytest.approx(1600.0)

    def test_sonnet_multiplier_is_point_two(self) -> None:
        usage = AttemptUsage("sonnet", None, 1000, 100, 2000, 0)
        assert compute_effective_tokens(usage) == pytest.approx(0.2 * 1600.0)

    def test_haiku_multiplier_is_point_zero_five(self) -> None:
        usage = AttemptUsage("haiku", None, 1000, 100, 2000, 0)
        assert compute_effective_tokens(usage) == pytest.approx(0.05 * 1600.0)

    def test_cache_write_tokens_do_not_count(self) -> None:
        # Only input / cache-READ / output feed the formula — cache-write is
        # excluded (matches the GitHub article's I/C/O definition).
        with_write = AttemptUsage("opus", None, 0, 0, 0, 5000)
        assert compute_effective_tokens(with_write) == pytest.approx(0.0)

    def test_unknown_model_uses_conservative_multiplier(self) -> None:
        usage = AttemptUsage("some-future-model", None, 1000, 0, 0, 0)
        assert compute_effective_tokens(usage) == pytest.approx(ET_MODEL_MULTIPLIER["opus"] * 1000)

    def test_attempt_usage_exposes_effective_tokens_property(self) -> None:
        usage = AttemptUsage("opus", None, 100, 0, 0, 0)
        assert usage.effective_tokens == pytest.approx(compute_effective_tokens(usage))


class TestCostBreakdown:
    def test_totals_and_splits_per_tier(self) -> None:
        usages = [
            AttemptUsage("opus", 1.0, 0, 0, 0, 0),
            AttemptUsage("opus", 2.0, 0, 0, 0, 0),
            AttemptUsage("sonnet", 0.5, 0, 0, 0, 0),
        ]
        breakdown = CostBreakdown.from_usages(usages)
        assert breakdown.total_usd == pytest.approx(3.5)
        assert breakdown.attempts == 3
        assert breakdown.per_tier_usd["opus"] == pytest.approx(3.0)
        assert breakdown.per_tier_usd["sonnet"] == pytest.approx(0.5)

    def test_opus_5_usage_record_costs_to_the_opus_tier(self) -> None:
        # A dated opus-5 usage record buckets under the ``opus`` tier and prices
        # from the price table — it never returns None nor crashes on the
        # frontier-generation id.
        usage = AttemptUsage("claude-opus-5", None, 1_000_000, 1_000_000, 0, 0)
        breakdown = CostBreakdown.from_usages([usage])
        # 1M input @ $5 + 1M output @ $25 = $30 at the opus rate.
        assert breakdown.total_usd == pytest.approx(30.0)
        assert breakdown.per_tier_usd == {"opus": pytest.approx(30.0)}
        assert UNPRICED_TIER not in breakdown.per_tier_usd

    def test_empty_is_zero(self) -> None:
        breakdown = CostBreakdown.from_usages([])
        assert breakdown.total_usd == pytest.approx(0.0)
        assert breakdown.attempts == 0
        assert breakdown.effective_tokens_total == pytest.approx(0.0)

    def test_effective_tokens_totalled_across_usages(self) -> None:
        usages = [
            AttemptUsage("opus", None, 1000, 0, 0, 0),
            AttemptUsage("haiku", None, 1000, 0, 0, 0),
        ]
        breakdown = CostBreakdown.from_usages(usages)
        # 1.0*1000 (opus) + 0.05*1000 (haiku) = 1050.
        assert breakdown.effective_tokens_total == pytest.approx(1050.0)

    def test_splits_by_layer_2_lane(self) -> None:
        usages = [
            AttemptUsage("opus", 1.0, 1000, 0, 0, 0, lane="subscription"),
            AttemptUsage("opus", 2.0, 1000, 0, 0, 0, lane="metered"),
            AttemptUsage("opus", 0.5, 1000, 0, 0, 0, lane="metered"),
        ]
        breakdown = CostBreakdown.from_usages(usages)
        assert breakdown.per_lane_usd["subscription"] == pytest.approx(1.0)
        assert breakdown.per_lane_usd["metered"] == pytest.approx(2.5)
        assert breakdown.per_lane_effective_tokens["subscription"] == pytest.approx(1000.0)
        assert breakdown.per_lane_effective_tokens["metered"] == pytest.approx(2000.0)

    def test_unattributed_lane_buckets_separately(self) -> None:
        # No explicit Layer-2 pin was configured for this dispatch — the lane is unknown, not guessed.
        usages = [AttemptUsage("opus", 1.0, 0, 0, 0, 0)]
        breakdown = CostBreakdown.from_usages(usages)
        assert set(breakdown.per_lane_usd) == {"unattributed"}

    def test_splits_by_phase(self) -> None:
        usages = [
            AttemptUsage("opus", 1.0, 0, 0, 0, 0, phase="coding"),
            AttemptUsage("opus", 2.0, 0, 0, 0, 0, phase="reviewing"),
            AttemptUsage("opus", 0.5, 0, 0, 0, 0, phase="reviewing"),
        ]
        breakdown = CostBreakdown.from_usages(usages)
        assert breakdown.per_phase_usd["coding"] == pytest.approx(1.0)
        assert breakdown.per_phase_usd["reviewing"] == pytest.approx(2.5)

    def test_unattributed_phase_buckets_separately(self) -> None:
        breakdown = CostBreakdown.from_usages([AttemptUsage("opus", 1.0, 0, 0, 0, 0)])
        assert set(breakdown.per_phase_usd) == {"unattributed"}

    def test_per_phase_dollars_sum_to_the_total(self) -> None:
        usages = [
            AttemptUsage("opus", 1.0, 0, 0, 0, 0, phase="coding"),
            AttemptUsage("haiku", 2.0, 0, 0, 0, 0, phase="reviewing"),
        ]
        breakdown = CostBreakdown.from_usages(usages)
        assert sum(breakdown.per_phase_usd.values()) == pytest.approx(breakdown.total_usd)


class TestCycleStart:
    def test_calendar_month_when_no_anchor(self) -> None:
        assert cycle_start(date(2026, 6, 14)) == date(2026, 6, 1)

    def test_anchor_day_most_recent_occurrence(self) -> None:
        # Anchor 15: on the 20th the cycle started this month's 15th.
        assert cycle_start(date(2026, 6, 20), anchor_day=15) == date(2026, 6, 15)

    def test_anchor_day_rolls_to_previous_month_before_anchor(self) -> None:
        # Anchor 15: on the 10th the cycle started LAST month's 15th.
        assert cycle_start(date(2026, 6, 10), anchor_day=15) == date(2026, 5, 15)

    def test_anchor_on_january_rolls_to_december(self) -> None:
        assert cycle_start(date(2026, 1, 5), anchor_day=20) == date(2025, 12, 20)

    def test_anchor_31_clamps_into_short_month(self) -> None:
        # Anchor 31 in February clamps to the 28th (2026 not a leap year).
        assert cycle_start(date(2026, 2, 27), anchor_day=31) == date(2026, 1, 31)
        assert cycle_start(date(2026, 3, 1), anchor_day=31) == date(2026, 2, 28)


class TestProjection:
    def test_linear_projection_scales_to_full_cycle(self) -> None:
        # Spent $50 over the first 10 days of a 30-day (June) calendar cycle.
        projected = project_month_end_usd(50.0, cycle_start_date=date(2026, 6, 1), today=date(2026, 6, 10))
        # 10 days elapsed (incl. today), 30-day cycle → 50 * 30/10 = 150.
        assert projected == pytest.approx(150.0)

    def test_first_day_projects_full_cycle_from_one_day(self) -> None:
        projected = project_month_end_usd(5.0, cycle_start_date=date(2026, 6, 1), today=date(2026, 6, 1))
        assert projected == pytest.approx(150.0)

    def test_december_cycle_projects_into_january(self) -> None:
        # December cycle (31 days): the next cycle start rolls into January.
        projected = project_month_end_usd(31.0, cycle_start_date=date(2026, 12, 1), today=date(2026, 12, 1))
        assert projected == pytest.approx(31.0 * 31)


class TestCostReport:
    def _report(self, total: float) -> CostReport:
        breakdown = CostBreakdown(total_usd=total, per_tier_usd={"opus": total}, attempts=1)
        return CostReport.build(
            breakdown,
            cycle_start_date=date(2026, 6, 1),
            today=date(2026, 6, 10),
        )

    def test_chip_is_compact_whole_dollars_with_period_label(self) -> None:
        assert self._report(48.4).chip() == "SDK mtd ≈$48"

    def test_chip_stays_tiny_at_high_spend(self) -> None:
        assert self._report(1234.0).chip() == "SDK mtd ≈$1234"

    def test_render_lines_show_spend_and_projection(self) -> None:
        lines = "\n".join(self._report(50.0).render_lines())
        assert "cycle-to-date: $50.00" in lines
        assert "projected end-of-cycle: $150.00" in lines
        assert "opus: $50.00" in lines

    def test_render_lines_omit_per_model_when_no_spend(self) -> None:
        report = CostReport.build(
            CostBreakdown(),
            cycle_start_date=date(2026, 6, 1),
            today=date(2026, 6, 10),
        )
        lines = "\n".join(report.render_lines())
        assert "per model" not in lines
        assert "cycle-to-date: $0.00" in lines

    def test_render_lines_show_effective_tokens_and_lane_split(self) -> None:
        breakdown = CostBreakdown(
            total_usd=3.0,
            per_tier_usd={"opus": 3.0},
            attempts=2,
            effective_tokens_total=1500.0,
            per_lane_usd={"subscription": 1.0, "metered": 2.0},
            per_lane_effective_tokens={"subscription": 500.0, "metered": 1000.0},
        )
        report = CostReport.build(
            breakdown,
            cycle_start_date=date(2026, 6, 1),
            today=date(2026, 6, 10),
        )
        lines = "\n".join(report.render_lines())
        assert "effective tokens (ET): 1,500" in lines
        assert "subscription: $1.00 (ET 500)" in lines
        assert "metered: $2.00 (ET 1,000)" in lines

    def test_render_lines_omit_per_lane_when_no_lane_split(self) -> None:
        lines = "\n".join(self._report(50.0).render_lines())
        assert "per lane" not in lines
