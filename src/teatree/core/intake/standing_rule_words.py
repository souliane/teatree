"""Whether an admin's words ask for a standing factory rule: a leading ``factory:``, or saying it should become one.

Every other message, a reply to a card and the factory's own relay of one included, is a one-off order.
"""

import re

_FACTORY_PREFIX = re.compile(r"\A\s*factory\s*:", re.IGNORECASE)
_ASKS_FOR_A_RULE = re.compile(
    r"\b(?:should|must|to)\s+(?:be|become)\s+a\s+standing\s+(?:factory\s+)?rule\b"
    r"|\b(?:make|keep|record|take)\s+(?:this|that|it)\s+(?:as\s+)?a\s+standing\s+(?:factory\s+)?rule\b"
    r"|\bas\s+a\s+standing\s+(?:factory\s+)?rule\b",
    re.IGNORECASE,
)


def asks_for_a_standing_rule(words: str) -> bool:
    return bool(_FACTORY_PREFIX.match(words) or _ASKS_FOR_A_RULE.search(words))
