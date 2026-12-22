"""A shard is a clean partition of its lane: every scenario in exactly one shard, none dropped or duplicated."""

import datetime
from pathlib import Path

import pytest

from teatree.eval.discovery import discover_specs
from teatree.eval.lane_shard import ShardSpecError, filter_specs_by_shard, parse_shard, resolve_rotating_shard
from teatree.eval.models import CLEAN_ROOM_LANE, EvalSpec


def _spec(name: str, lane: str = CLEAN_ROOM_LANE) -> EvalSpec:
    return EvalSpec(
        name=name,
        scenario="s",
        agent_path="a",
        prompt="p",
        matchers=(),
        source_path=Path("x.yaml"),
        lane=lane,
    )


def _real_lane_specs(lane: str) -> list[EvalSpec]:
    return [spec for spec in discover_specs() if spec.lane == lane]


class TestParseShard:
    def test_none_and_empty_mean_no_sharding(self) -> None:
        assert parse_shard(None) is None
        assert parse_shard("") is None
        assert parse_shard("   ") is None

    def test_parses_index_total(self) -> None:
        assert parse_shard("2/6") == (2, 6)
        assert parse_shard("1/1") == (1, 1)

    @pytest.mark.parametrize("bad", ["abc", "1", "1/", "/3", "1/2/3", "0/3", "4/3", "1/0", "-1/3"])
    def test_malformed_or_out_of_range_fails_loud(self, bad: str) -> None:
        with pytest.raises(ShardSpecError):
            parse_shard(bad)


class TestFilterSpecsByShard:
    def test_no_shard_returns_specs_unchanged(self) -> None:
        specs = [_spec("b"), _spec("a")]
        assert filter_specs_by_shard(specs, None) is specs
        assert filter_specs_by_shard(specs, "") is specs

    def test_shards_partition_with_nothing_dropped_or_duplicated(self) -> None:
        specs = [_spec(f"s{n:03d}") for n in range(30)]
        total = 4
        collected: list[str] = []
        for index in range(1, total + 1):
            collected.extend(s.name for s in filter_specs_by_shard(specs, f"{index}/{total}"))
        assert sorted(collected) == sorted(s.name for s in specs)
        assert len(collected) == len(set(collected))  # no scenario in two shards

    def test_shard_sizes_differ_by_at_most_one(self) -> None:
        specs = [_spec(f"s{n:03d}") for n in range(30)]
        total = 4
        sizes = [len(filter_specs_by_shard(specs, f"{i}/{total}")) for i in range(1, total + 1)]
        assert max(sizes) - min(sizes) <= 1

    def test_partition_is_deterministic_by_name(self) -> None:
        forward = [_spec("c"), _spec("a"), _spec("b")]
        backward = list(reversed(forward))
        assert [s.name for s in filter_specs_by_shard(forward, "1/3")] == [
            s.name for s in filter_specs_by_shard(backward, "1/3")
        ]


class TestRotatingShard:
    """A nightly lane pinned to a literal ``1/16`` runs the same sixteenth forever.

    ``rotate/<total>`` walks the shards one per UTC day, so the catalog is covered
    over time while every single run stays deterministic (one date -> one shard) and
    reproducible (the resolved token is reported, and passing it back replays the
    exact subset).
    """

    def test_a_fixed_token_is_returned_untouched_with_no_reason(self) -> None:
        resolution = resolve_rotating_shard("3/16")
        assert resolution.token == "3/16"
        assert resolution.reason is None

    def test_absent_shard_stays_absent(self) -> None:
        assert resolve_rotating_shard(None).token is None
        assert resolve_rotating_shard("").token == ""

    def test_the_same_date_always_resolves_to_the_same_shard(self) -> None:
        day = datetime.date(2026, 9, 2)
        assert resolve_rotating_shard("rotate/16", today=day).token == (
            resolve_rotating_shard("rotate/16", today=day).token
        )

    def test_consecutive_days_walk_every_shard_exactly_once_per_cycle(self) -> None:
        total = 16
        start = datetime.date(2026, 9, 2)
        tokens = [
            resolve_rotating_shard(f"rotate/{total}", today=start + datetime.timedelta(days=offset)).token
            for offset in range(total)
        ]
        assert sorted(tokens) == sorted(f"{index}/{total}" for index in range(1, total + 1))

    def test_the_rotation_does_not_restart_at_a_year_boundary(self) -> None:
        last = resolve_rotating_shard("rotate/16", today=datetime.date(2026, 12, 31)).token
        first = resolve_rotating_shard("rotate/16", today=datetime.date(2027, 1, 1)).token
        assert first != last

    def test_the_reason_states_which_shard_and_why(self) -> None:
        day = datetime.date(2026, 9, 2)
        reason = resolve_rotating_shard("rotate/16", today=day).reason
        assert reason is not None
        assert "rotate/16" in reason
        assert day.isoformat() in reason
        assert str(day.toordinal()) in reason

    def test_a_rotating_token_selects_that_days_shard_of_the_specs(self) -> None:
        specs = [_spec(f"s{n:03d}") for n in range(32)]
        day = datetime.date(2026, 9, 2)
        expected = filter_specs_by_shard(specs, resolve_rotating_shard("rotate/16", today=day).token)
        assert [s.name for s in filter_specs_by_shard(specs, "rotate/16", today=day)] == [s.name for s in expected]

    @pytest.mark.parametrize("token", ["rotate/0", "rotate/", "rotate/x", "rotate"])
    def test_a_malformed_rotating_total_fails_loud(self, token: str) -> None:
        with pytest.raises(ShardSpecError):
            resolve_rotating_shard(token)
