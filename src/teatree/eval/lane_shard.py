"""Run one shard of an eval lane: a deterministic slice of its scenarios, sorted by their unique names.

Every scenario lands in exactly one shard, none dropped and none duplicated.
:func:`filter_specs_by_shard` is the one place ``t3 eval run --shard`` and the ladder resolve a
shard through; ``rotate/<total>`` walks the shards one day after another.
"""

import dataclasses
import datetime

from teatree.eval.models import EvalSpec

#: The most scenarios one selection meters before it is cut (``changed_scenarios``).
MAX_SCENARIOS_PER_SHARD = 14

#: A shard token is exactly two ``/``-separated fields: ``index/total``.
_SHARD_FIELD_COUNT = 2


class ShardSpecError(ValueError):
    """A malformed or out-of-range ``--shard``/matrix shard token."""


def parse_shard(shard: str | None) -> tuple[int, int] | None:
    """Parse an ``"index/total"`` shard token into 1-based ``(index, total)``.

    ``None`` or empty → ``None`` (no sharding; the whole lane). A malformed token
    (not ``i/N``, non-positive, or ``index > total``) raises :class:`ShardSpecError`
    so a typo fails loud rather than silently running an empty or wrong subset.
    """
    if shard is None:
        return None
    shard = shard.strip()
    if not shard:
        return None
    parts = shard.split("/")
    if len(parts) != _SHARD_FIELD_COUNT or not all(part.strip().isdigit() for part in parts):
        msg = f"malformed --shard {shard!r}; expected 'index/total' (1-based), e.g. '2/6'"
        raise ShardSpecError(msg)
    index, total = int(parts[0]), int(parts[1])
    if total < 1 or index < 1 or index > total:
        msg = f"out-of-range --shard {shard!r}; need 1 <= index <= total and total >= 1"
        raise ShardSpecError(msg)
    return index, total


#: The ``index`` field that asks for a DATE-ROTATED shard instead of a fixed one.
ROTATING_SHARD_INDEX = "rotate"


@dataclasses.dataclass(frozen=True)
class ShardResolution:
    """A shard token as the run will actually use it, plus why — ``None`` when fixed."""

    token: str | None
    reason: str | None


def resolve_rotating_shard(shard: str | None, *, today: datetime.date | None = None) -> ShardResolution:
    """Resolve a ``rotate/<total>`` token to the concrete ``index/total`` for *today*.

    A nightly lane pinned to a literal ``1/16`` meters the same sixteenth of the
    catalog every night, so the other fifteen sixteenths are never exercised
    nightly. ``rotate/16`` advances one shard per UTC day, covering the catalog over
    a 16-day cycle while keeping both properties the fixed token had: DETERMINISTIC
    (one date resolves to one shard, on every runner and on every re-run) and
    REPRODUCIBLE (:attr:`ShardResolution.reason` states the resolved shard and the
    date arithmetic behind it, and passing the resolved token back replays exactly
    that subset). The day number is the proleptic ordinal rather than the
    day-of-year, so the cycle does not jump phase at a year boundary.

    A fixed or absent token is returned untouched with no reason, so every existing
    caller and every pinned ``index/total`` behaves exactly as before.
    """
    if shard is None or not shard.strip():
        return ShardResolution(shard, None)
    index_field, _, total_field = shard.strip().partition("/")
    if index_field.strip().lower() != ROTATING_SHARD_INDEX:
        return ShardResolution(shard, None)
    total_field = total_field.strip()
    if not total_field.isdigit() or int(total_field) < 1:
        msg = f"malformed --shard {shard!r}; expected '{ROTATING_SHARD_INDEX}/total' (total >= 1), e.g. 'rotate/16'"
        raise ShardSpecError(msg)
    total = int(total_field)
    day = today or datetime.datetime.now(datetime.UTC).date()
    index = day.toordinal() % total + 1
    reason = f"{shard} -> {index}/{total} (UTC {day.isoformat()}, day ordinal {day.toordinal()} mod {total})"
    return ShardResolution(f"{index}/{total}", reason)


def _shard_slice(count: int, index: int, total: int) -> tuple[int, int]:
    """Return the ``[start, stop)`` of the *index*-th of *total* contiguous shards.

    The remainder is spread one-per-shard across the leading shards, so shard
    sizes differ by at most one and the union of all shards is exactly
    ``[0, count)`` — a clean partition with nothing dropped or duplicated.
    """
    base, extra = divmod(count, total)
    start = (index - 1) * base + min(index - 1, extra)
    size = base + (1 if index - 1 < extra else 0)
    return start, start + size


def filter_specs_by_shard(
    specs: list[EvalSpec], shard: str | None, *, today: datetime.date | None = None
) -> list[EvalSpec]:
    """Return the *index*-th of *total* shards of *specs* (sorted by name).

    ``None``/empty shard → *specs* unchanged. A ``rotate/<total>`` token resolves
    here too, so no caller can select a different subset than the one it reports.
    The specs are sorted by their unique name first, so the same shard token always
    selects the same scenarios. This is the single chokepoint the ``--shard`` CLI
    flag and the CI matrix both resolve through.
    """
    parsed = parse_shard(resolve_rotating_shard(shard, today=today).token)
    if parsed is None:
        return specs
    index, total = parsed
    ordered = sorted(specs, key=lambda spec: spec.name)
    start, stop = _shard_slice(len(ordered), index, total)
    return ordered[start:stop]
