"""The write cap's limits: read from the writer's own environment, never from a setting the worker can write."""

import os
from dataclasses import dataclass

from teatree.forge_writer.rules import caps

PER_ITEM_PER_HOUR_SETTING = "FACTORY_FORGE_WRITER_CAP_PER_ITEM_PER_HOUR"
PER_DAY_SETTING = "FACTORY_FORGE_WRITER_CAP_PER_DAY"


class WriteLimitsError(ValueError):
    pass


def _whole_number(setting: str, default: int) -> int:
    raw = os.environ.get(setting, "").strip()
    if not raw:
        return default
    if not raw.isdecimal() or int(raw) < 1:
        msg = f"{setting}={raw!r} is not a positive whole number"
        raise WriteLimitsError(msg)
    return int(raw)


@dataclass(frozen=True, slots=True)
class WriteLimits:
    per_item_per_hour: int = caps.PER_ITEM_PER_HOUR_CEILING
    per_day: int = caps.PER_DAY_CEILING

    @classmethod
    def from_environment(cls) -> "WriteLimits":
        limits = cls(
            per_item_per_hour=_whole_number(PER_ITEM_PER_HOUR_SETTING, caps.PER_ITEM_PER_HOUR_CEILING),
            per_day=_whole_number(PER_DAY_SETTING, caps.PER_DAY_CEILING),
        )
        if reason := caps.refusal(limits.per_item_per_hour, limits.per_day):
            raise WriteLimitsError(reason)
        return limits
