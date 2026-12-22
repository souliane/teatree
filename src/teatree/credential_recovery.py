"""Setting a routed account aside after a refusal, and offering it again once it recovers."""

import datetime as dt
import logging
from functools import partial

from teatree.core.models.anthropic_token_usage import AnthropicTokenUsage, TokenHealthReading
from teatree.credential_config import PassPathSelector, TokenKind, oauth_prober, readable_account_available
from teatree.credential_health import SourceHealth, fully_held, none_usable, recheck_held, set_aside
from teatree.credential_readings import funded_key_reading, funded_reading
from teatree.llm.rate_limits import RateLimitProbeError, read_api_key_status
from teatree.paid_gate import paid_verdict
from teatree.utils.secrets import SecretStoreError

logger = logging.getLogger(__name__)


def set_account_aside(account: str, health: SourceHealth, *, now: dt.datetime) -> None:
    """Set aside the account a refused dispatch signed with, bound to the credential stored for it now.

    An unreadable store leaves the fingerprint unknown, so only a probe offers the account again.
    """
    try:
        value = PassPathSelector.read_account(account)
    except SecretStoreError:
        value = ""
    set_aside(account, health, now=now, value=value)


def record_funded(account: str, *, now: dt.datetime) -> None:
    """Record *account* as funded: it just served a billed turn, so selection offers it ahead of an unread one."""
    AnthropicTokenUsage.objects.record(account, funded_reading(), now=now)


def set_login_aside_and_reselect(
    *, scope: str, account: str, health: SourceHealth, now: dt.datetime, owner: str = ""
) -> str | None:
    """Set a refused login aside and name the next healthy one of the same pool; raises when none is left."""
    set_account_aside(account, health, now=now)
    return PassPathSelector().select(TokenKind.OAUTH, scope, owner=owner)


def kinds_with_no_usable_account(now: dt.datetime) -> frozenset[TokenKind]:
    return frozenset(kind for kind in TokenKind if none_usable(PassPathSelector.pool(kind), now))


def fully_held_kinds(now: dt.datetime) -> frozenset[TokenKind]:
    """The credential kinds whose every pool account is held."""
    return frozenset(kind for kind in TokenKind if fully_held(PassPathSelector.pool(kind), now))


def _probe(kind: TokenKind, value: str) -> TokenHealthReading | None:
    """A reading of the credential, or ``None``; a metered key is not probed while a login can serve."""
    if kind is TokenKind.OAUTH:
        return oauth_prober().probe(value)
    if not paid_verdict().opens_metered:
        return None
    try:
        return funded_key_reading(read_api_key_status(value))
    except RateLimitProbeError:
        return None


def release_recovered_accounts(now: dt.datetime) -> list[str]:
    """The held accounts of every pool, the instance's and each person's, that are offered again from *now*.

    A person's own key is offered again only once it changed: a probe is a billed call on their key.
    """
    released = []
    persons_only = PassPathSelector.persons_only()
    for kind in TokenKind:
        own_probe = oauth_prober().probe if kind is TokenKind.OAUTH else _unprobed
        for accounts, probe in (
            (PassPathSelector.pool(kind), partial(_probe, kind)),
            (persons_only.get(kind, []), own_probe),
        ):
            released += recheck_held(accounts, now=now, read=PassPathSelector.read_account, probe=probe)
    return released


def own_pool_can_serve(kind: TokenKind, owner: str, *, now: dt.datetime) -> bool:
    return bool(owner) and readable_account_available(kind, owner=owner, now=now)


def _unprobed(_value: str) -> None:
    return None
