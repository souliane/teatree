"""A decision the owner recorded once, so a session may carry it out without asking them again."""

import dataclasses
from collections.abc import Callable

from teatree.core.modelkit.question_card import CardOption


@dataclasses.dataclass(frozen=True, slots=True)
class RecordedRule:
    """One card shape a producer raises and the single answer the owner's rule gives it.

    ``still_holds`` re-reads the condition the rule rests on from the card's dedupe marker, because a
    card outlives the moment it was true.
    """

    key: str
    marker_prefix: str
    options: tuple[CardOption, ...]
    answer: str
    still_holds: Callable[[str], bool]
