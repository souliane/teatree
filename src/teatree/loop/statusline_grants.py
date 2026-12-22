"""The statusline mark for owner-grant uses whose quote was not found in its source, so the owner can audit them."""

import datetime as dt
import logging

from django.apps import apps
from django.utils import timezone

logger = logging.getLogger(__name__)

AUDIT_WINDOW = dt.timedelta(hours=24)


def unverified_grant_clause() -> str:
    """``N unverified grant uses`` for the last day, else ``""``; a failed read drops the clause, never the line."""
    try:
        uses = apps.get_model("core", "OwnerGrantUse").objects
        count = uses.filter(verified=False, used_at__gte=timezone.now() - AUDIT_WINDOW).count()
    except Exception:
        logger.debug("owner grant uses unreadable; the clause is dropped", exc_info=True)
        return ""
    return f"{count} unverified grant {'use' if count == 1 else 'uses'}" if count else ""
