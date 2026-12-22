from dataclasses import dataclass
from typing import Self

from teatree.core.overlay import OverlayConfig
from teatree.core.overlay_loader import get_overlay
from teatree.forge_writer.slack_log import log_channel
from teatree.seam_default import overlay_settings as shipped
from teatree.seam_default.credentials import FACTORY_OVERLAY


@dataclass(frozen=True, slots=True)
class WriteLimits:
    per_item_per_hour: int
    per_day: int
    label_allowlist: tuple[str, ...]

    @classmethod
    def of(cls, config: OverlayConfig) -> Self:
        return cls(
            per_item_per_hour=int(
                getattr(config, "forge_write_cap_per_item_per_hour", shipped.FORGE_WRITE_CAP_PER_ITEM_PER_HOUR)
            ),
            per_day=int(getattr(config, "forge_write_cap_per_day", shipped.FORGE_WRITE_CAP_PER_DAY)),
            label_allowlist=tuple(getattr(config, "forge_write_label_allowlist", shipped.FORGE_WRITE_LABEL_ALLOWLIST)),
        )

    @classmethod
    def current(cls) -> Self:
        return cls.of(get_overlay(FACTORY_OVERLAY).config)

    @property
    def log_destination(self) -> str:
        """The forge write log channel, read from the one home the separate writer reads it from."""
        return log_channel()
