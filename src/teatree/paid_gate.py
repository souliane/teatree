"""Whether a subscription login can still serve a run — the one verdict every paid route asks.

A paid route (the API key, a metered provider pin, a probe signed with a paid credential) is used only
once no login can. Each distinct login is in one :class:`LoginState`, read from its own stored reading:

* ``ROOM`` — a fresh reading says it can serve;
* ``SPENT`` — a fresh MEASURED reading rules it out (a synthesized refusal is never a measurement);
* ``UNCONFIRMED`` — it was refused and no reading confirms it, so the refusal alone opens nothing;
* ``UNREAD`` — it has no fresh reading yet; one failed read keeps paid routes closed;
* ``CANNOT_SERVE`` — held for a refusal with no reset, or unread for :data:`UNREAD_GRACE` since its reading went stale
  despite a re-read, so it no longer keeps paid routes closed.

The verdict only reads stored rows, so admission can ask it on every task; :func:`reread_logins` is what keeps the
readings current while any login is out or unread. A login listed twice under one organisation counts once.
"""

import datetime as dt
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum

from django.utils import timezone

from teatree.account_headroom import usage_note
from teatree.core.models import AnthropicTokenUsage, TaskAttempt, UsageWindowState
from teatree.credential_config import ENV_OAUTH_ACCOUNT, AccountProber, PassPathSelector, TokenKind, oauth_prober
from teatree.credential_health import is_held
from teatree.credential_refresh import refresh_oauth_readings
from teatree.llm.anthropic_limits import LimitCause

UNREAD_GRACE = dt.timedelta(minutes=15)

#: The ``UsageWindowState.cause`` recorded when the WHOLE subscription lane parked because every configured account
#: drained — distinct from a single-account cause for audit and notify wording.
ALL_ACCOUNTS_EXHAUSTED_CAUSE = "all_accounts_exhausted"

#: The causes that mean the PLANS are spent rather than momentarily throttled. Everything else a subscription-lane
#: window can carry (``rate_limit``, ``api_credit``, ``provider_budget``, ``leak_blocked``) leaves the lane on plans.
EXHAUSTION_CAUSES: frozenset[str] = frozenset(
    {
        LimitCause.SUBSCRIPTION_SESSION.value,
        LimitCause.SUBSCRIPTION_WEEKLY.value,
        ALL_ACCOUNTS_EXHAUSTED_CAUSE,
    },
)


class LoginState(StrEnum):
    """In the order a duplicate entry of one organisation is believed: the most informative reading wins."""

    ROOM = "has room"
    SPENT = "spent"
    UNCONFIRMED = "refused, no reading confirms it"
    UNREAD = "not read yet"
    CANNOT_SERVE = "cannot serve"


_OUT = frozenset({LoginState.SPENT, LoginState.CANNOT_SERVE})
_BELIEF = {state: rank for rank, state in enumerate(LoginState)}


@dataclass(frozen=True, slots=True)
class LoginVerdict:
    account: str
    state: LoginState
    detail: str
    out_since: dt.datetime | None = None
    window_id: int | None = None

    def __str__(self) -> str:
        return f"{self.account}: {self.state.value} ({self.detail})"


@dataclass(frozen=True, slots=True)
class PaidVerdict:
    """What the logins say about paying: *logins* is empty while nothing is recorded as out or unread."""

    logins: tuple[LoginVerdict, ...] = ()
    no_login: bool = False

    @property
    def every_login_out(self) -> bool:
        """Every login is spent or cannot serve and one is MEASURED spent, so an outage alone opens nothing."""
        states = {login.state for login in self.logins}
        return LoginState.SPENT in states and states <= _OUT

    @property
    def opens_metered(self) -> bool:
        """Whether a paid route may be used: no subscription login is configured, or none can serve."""
        return self.no_login or self.every_login_out

    @property
    def outage(self) -> str:
        """Names the outage by the open plan window, else by when the last login went out."""
        if windows := [login.window_id for login in self.logins if login.window_id is not None]:
            return f"window-{max(windows)}"
        if went_out := [login.out_since for login in self.logins if login.out_since is not None]:
            return f"since-{max(went_out).isoformat()}"
        return "unknown-start"

    @property
    def reason(self) -> str:
        if self.no_login:
            return "no subscription login is configured"
        return "; ".join(map(str, self.logins)) or "no login is recorded as out or unread"


def open_plan_window(now: dt.datetime | None = None) -> UsageWindowState | None:
    """The uncleared plan-exhaustion window still covering the subscription lane, or ``None``."""
    moment = now or timezone.now()
    window = UsageWindowState.objects.active_for_lane(TaskAttempt.Lane.SUBSCRIPTION)
    return (
        window if window is not None and window.cause in EXHAUSTION_CAUSES and not window.should_clear(moment) else None
    )


def _anything_out_or_unread(now: dt.datetime) -> bool:
    return any(row.is_ruled_out(now) or row.unread_since is not None for row in AnthropicTokenUsage.objects.all())


def _login(path: str, row: AnthropicTokenUsage | None, now: dt.datetime) -> LoginVerdict:
    if row is None or not row.is_fresh(now):
        since = None if row is None else row.unreadable_since
        if since is not None and now - since >= UNREAD_GRACE:
            return LoginVerdict(path, LoginState.CANNOT_SERVE, f"unread since {since:%H:%M}Z", out_since=since)
        return LoginVerdict(path, LoginState.UNREAD, "no fresh reading")
    if not row.is_ruled_out(now):
        note = usage_note(row.utilization_5h, row.utilization_7d, status_5h=row.status_5h)
        return LoginVerdict(path, LoginState.ROOM, note)
    if is_held(row):
        return LoginVerdict(path, LoginState.CANNOT_SERVE, row.status_5h, out_since=row.exhausted_since)
    if row.is_measured:
        frees_up = row.frees_up_at
        detail = f"until {frees_up:%d %b %H:%M}Z" if frees_up else "no reset known"
        return LoginVerdict(path, LoginState.SPENT, detail, row.exhausted_since)
    return LoginVerdict(path, LoginState.UNCONFIRMED, "set aside without a measured reading")


def _one_per_organization(
    pool: Iterable[str], rows: dict[str, AnthropicTokenUsage], now: dt.datetime
) -> tuple[LoginVerdict, ...]:
    believed: dict[str, LoginVerdict] = {}
    for path in pool:
        row = rows.get(path)
        verdict = _login(path, row, now)
        key = row.organization_id if row is not None and row.organization_id else path
        if key not in believed or _BELIEF[verdict.state] < _BELIEF[believed[key].state]:
            believed[key] = verdict
    return tuple(believed.values())


def paid_verdict(now: dt.datetime | None = None) -> PaidVerdict:
    """The verdict of the stored readings at *now*; it sends no request."""
    moment = now or timezone.now()
    pool = PassPathSelector.pool(TokenKind.OAUTH)
    window = open_plan_window(moment)
    if not pool:
        ambient = LoginVerdict(
            ENV_OAUTH_ACCOUNT,
            LoginState.SPENT if window is not None else LoginState.ROOM,
            "its plan window is open" if window is not None else "no plan window is open",
            window_id=window.pk if window is not None else None,
        )
        return PaidVerdict((ambient,), no_login=not PassPathSelector.read_account(ENV_OAUTH_ACCOUNT))
    if window is None and not _anything_out_or_unread(moment):
        return PaidVerdict()
    rows = AnthropicTokenUsage.objects.in_bulk(pool, field_name="pass_path")
    return PaidVerdict(_one_per_organization(pool, rows, moment))


def every_login_out(now: dt.datetime | None = None) -> bool:
    """:attr:`PaidVerdict.every_login_out` that reads no stored pool while nothing is recorded as out or unread."""
    moment = now or timezone.now()
    if open_plan_window(moment) is None and not _anything_out_or_unread(moment):
        return False
    return paid_verdict(moment).every_login_out


def reread_logins(now: dt.datetime, *, prober: AccountProber | None = None) -> None:
    """Read again every login without a fresh reading while any is out or unread; a failed read starts its clock."""
    pool = PassPathSelector.pool(TokenKind.OAUTH)
    if pool and (open_plan_window(now) is not None or _anything_out_or_unread(now)):
        refresh_oauth_readings(pool, now=now, prober=prober or oauth_prober())
