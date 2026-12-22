"""The loop's one automatic caller of a landing round, on the owner's own factory repository."""

import logging
from dataclasses import dataclass
from typing import ClassVar

from django.utils import timezone

from teatree.loop.scanners.base import ScanSignal

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class LandingRoundTrigger:
    colleague_action: ClassVar[str | None] = None
    name: str = "landing_round_trigger"

    @staticmethod
    def scan() -> list[ScanSignal]:
        from teatree.core.management.commands._landing_round_start import land_ready_rounds

        logger.info("%s", land_ready_rounds(timezone.now()))
        return []
