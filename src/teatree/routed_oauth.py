"""Which subscription accounts a scope routes to, and whether any of them can serve now."""

import datetime as dt
import logging

from teatree.account_headroom import windows_measured
from teatree.core.models.anthropic_token_usage import AnthropicTokenUsage
from teatree.credential_config import PassPathSelector, TokenKind, oauth_prober

logger = logging.getLogger(__name__)


def routed_oauth_paths(scope: str | None) -> list[str]:
    everywhere = PassPathSelector.pool(TokenKind.OAUTH)
    if scope is None:
        return everywhere
    return list(dict.fromkeys([*PassPathSelector.pool(TokenKind.OAUTH, scope), *everywhere]))


def routed_oauth_health(paths: list[str], *, now: dt.datetime) -> bool | None:
    prober = oauth_prober()
    unreadable = False
    healthy = False
    for path in paths:
        try:
            reading = prober.read(path)
        except Exception:
            logger.warning("OAuth health probe raised for %s", path, exc_info=True)
            unreadable = True
            continue
        if reading is None:
            unreadable = True
            continue
        if not reading.verified or not windows_measured(reading.utilization_5h, reading.utilization_7d):
            unreadable = True
            continue
        AnthropicTokenUsage.objects.record(path, reading, now=now)
        if not reading.is_exhausted:
            healthy = True
    return True if healthy else None if unreadable else False
