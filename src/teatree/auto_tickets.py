"""Which loops may open a ticket row that no person named.

``FACTORY_AUTO_TICKETS`` is a comma list of :class:`AutoSource` names. Unset or ``all``, every source may, in either
mode; ``none`` lists no source. A refusal only stops a new row: one already named is served as before. A forge
issue nobody asked for is ``core/issue_writes/issue_origin.py``'s to allow, and the self-improve monitor has switches
of its own. A person's own command, the coordinator they talk to and the rows a checkout makes never ask here.
"""

import logging
from enum import StrEnum
from time import monotonic

from teatree.deployment_mode import AUTO_TICKETS_SETTING, parse_listed

logger = logging.getLogger(__name__)

#: One loop tick: a refusal repeats on every tick, so it is said once per source in this window.
REFUSAL_LOG_WINDOW_SECONDS = 300


class AutoSource(StrEnum):
    FOLLOWUP_SYNC = "followup_sync"
    INTAKE = "intake"
    OWN_MR = "own_mr"
    REVIEWER = "reviewer"
    CORRECTION = "correction"
    DOCS_REFRESH = "docs_refresh"
    DIRECTIVE = "directive"
    RENOVATE = "renovate"


_refusal_logged_at: dict[AutoSource, float] = {}


def can_auto_create(source: AutoSource) -> bool:
    listed = parse_listed(AUTO_TICKETS_SETTING, AutoSource)
    allowed = listed is None or source in listed
    now = monotonic()
    if not allowed and now - _refusal_logged_at.get(source, float("-inf")) >= REFUSAL_LOG_WINDOW_SECONDS:
        _refusal_logged_at[source] = now
        logger.info("no ticket is opened for %s on this instance (%s)", source, AUTO_TICKETS_SETTING)
    return allowed
