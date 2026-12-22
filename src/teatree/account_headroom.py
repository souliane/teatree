r"""The ONE headroom ranking — which of several accounts has the most room left.

The rules it stands on live here too: whether both windows of a reading are known, and
whether a window is spent.

The live routing selector (``teatree.credential_config``) ranks cached health rows built
with :meth:`AccountHeadroom.at`.

A dependency-free foundation leaf (``teatree.llm.rate_limits`` only) with no Django import.

The rank is: first the accounts not yet STRAINED (five-hour window at the warning line,
or weekly), then the rest; within each, the most weekly headroom per share of the week
still ahead (an allowance that expires sooner is spent first), then the freer five-hour
window, then the caller's own declared :attr:`AccountHeadroom.order`, then the account name.
Having no five-hour limit gives no preference: it only means that window never blocks. An
organisation listed twice is ranked once, and :func:`choose` keeps the current pick until
another account is ahead of it by :data:`SWITCH_MARGIN`.

TOKEN-FREE: ``account`` is a ``pass`` entry path or a positional ``token[N]`` label, never
a token value.
"""

import datetime as dt
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

from teatree.llm.rate_limits import NO_LIMIT_STATUS, used_fraction

UTILIZATION_5H_LIMIT = 0.95
UTILIZATION_7D_LIMIT = 0.99
#: The STRAINED band, below the exhaustion limits above: a warning precedes exhaustion.
#: Routing ranks an account that reaches it behind every other, and ``t3 tokens`` renders it WARNING.
WARNING_5H = 0.80
WARNING_7D = 0.90
REJECTED_STATUS = "rejected"

WEEK = dt.timedelta(days=7)
#: A week with less than this left counts as this much, so a reset minutes away cannot make a weekly pace unbounded.
MIN_WEEK_LEFT = dt.timedelta(hours=1) / WEEK
#: How far ahead of the current pick, in weekly pace, another account must be before the pick moves.
SWITCH_MARGIN = 0.25


@dataclass(frozen=True)
class AccountReading:
    """What a probe or the health cache says of one account: both windows with their resets, and whose it is."""

    organization: str
    utilization_5h: float | None
    reset_5h: dt.datetime | None
    utilization_7d: float | None
    reset_7d: dt.datetime | None


@dataclass(frozen=True)
class AccountHeadroom:
    """One eligible account's headroom at a chosen instant, and its resulting score."""

    account: str
    order: int
    headroom_5h: float
    headroom_7d: float
    week_left: float = 1.0
    organization: str = ""

    @classmethod
    def at(cls, account: str, order: int, reading: AccountReading, at: dt.datetime) -> "AccountHeadroom":
        """The account's row at *at*: a window already reset reads fully free, an unknown weekly reset a full week."""
        return cls(
            account=account,
            order=order,
            headroom_5h=headroom_at(reading.utilization_5h, reading.reset_5h, at)[0],
            headroom_7d=headroom_at(reading.utilization_7d, reading.reset_7d, at)[0],
            week_left=_week_left(reading.reset_7d, at),
            organization=reading.organization,
        )

    @property
    def binding_headroom(self) -> float:
        """The scarcer window's free fraction — what actually throttles the run."""
        return min(self.headroom_5h, self.headroom_7d)

    @property
    def strained(self) -> bool:
        return self.headroom_5h <= 1.0 - WARNING_5H or self.headroom_7d <= 1.0 - WARNING_7D

    @property
    def weekly_pace(self) -> float:
        """The weekly headroom per share of the week still ahead — above 1 when the allowance would expire unused."""
        return self.headroom_7d / self.week_left


def _week_left(reset: dt.datetime | None, at: dt.datetime) -> float:
    if reset is None or reset <= at:
        return 1.0
    return min(1.0, max(MIN_WEEK_LEFT, (reset - at) / WEEK))


def windows_measured(utilization_5h: float | None, utilization_7d: float | None) -> bool:
    """Whether both windows carry a figure; one nobody could read is unknown, never free headroom."""
    return utilization_5h is not None and utilization_7d is not None


def spent_windows(
    utilization_5h: float | None, utilization_7d: float | None, *, status_5h: str, status_7d: str
) -> tuple[bool, bool]:
    """Whether the five-hour and the weekly window are spent: refused, or at the limit."""
    five_hour, week = (
        status == REJECTED_STATUS or (utilization is not None and utilization >= limit)
        for utilization, limit, status in (
            (utilization_5h, UTILIZATION_5H_LIMIT, status_5h),
            (utilization_7d, UTILIZATION_7D_LIMIT, status_7d),
        )
    )
    return five_hour, week


def usage_note(utilization_5h: float | None, utilization_7d: float | None, *, status_5h: str) -> str:
    """One login's two windows in words, for the line that says why it was picked."""
    if utilization_5h is None or utilization_7d is None:
        return "no reading of both windows"
    five_hour = "no five-hour limit" if status_5h == NO_LIMIT_STATUS else f"five-hour {utilization_5h:.0%} used"
    return f"{five_hour}, weekly {utilization_7d:.0%} used"


def headroom_at(utilization: float | None, reset: dt.datetime | None, at: dt.datetime) -> tuple[float, bool]:
    """The window's free fraction at *at*, and whether it resets by then.

    A window resetting at or before *at* is fully free by then, however spent it reads
    now — that projection is the whole point of taking the reset timestamps into account.
    """
    if reset is not None and reset <= at:
        return 1.0, True
    return max(0.0, 1.0 - used_fraction(utilization)), False


def sort_key(entry: AccountHeadroom) -> tuple[bool, float, float, int, str]:
    """The ONE ordering, exported so a caller ranking its OWN row type reuses it verbatim."""
    return (entry.strained, -entry.weekly_pace, -entry.headroom_5h, entry.order, entry.account)


def rank(entries: Iterable[AccountHeadroom]) -> tuple[AccountHeadroom, ...]:
    """*entries* richest-first, deterministically, an organisation listed twice once."""
    first_of_organization: dict[str, AccountHeadroom] = {}
    for entry in sorted(entries, key=sort_key):
        first_of_organization.setdefault(entry.organization or entry.account, entry)
    return tuple(first_of_organization.values())


def choose(entries: Sequence[AccountHeadroom], current: str | None) -> AccountHeadroom | None:
    """The first of *entries*, unless *current* is one of them and no other is ahead of it by :data:`SWITCH_MARGIN`."""
    ranked = rank(entries)
    if not ranked:
        return None
    best = ranked[0]
    held = next((entry for entry in entries if entry.account == current), None)
    if held is None:
        return best
    same_organization = bool(held.organization) and held.organization == best.organization
    within_margin = held.strained == best.strained and best.weekly_pace - held.weekly_pace < SWITCH_MARGIN
    return held if same_organization or within_margin else best


@dataclass(frozen=True)
class WindowReserve:
    min_5h_free: float = 0.40
    min_7d_free: float = 0.30

    def __post_init__(self) -> None:
        for value in (self.min_5h_free, self.min_7d_free):
            if not 0 <= value <= 1:
                msg = "eval reserve fractions must be finite values in [0, 1]"
                raise ValueError(msg)

    @classmethod
    def from_environment(cls, env: Mapping[str, str]) -> "WindowReserve":
        def read(name: str, default: float) -> float:
            raw = env.get(name, "").strip()
            return float(raw) if raw else default

        return cls(
            min_5h_free=read("EVAL_RESERVE_5H_FREE", cls.min_5h_free),
            min_7d_free=read("EVAL_RESERVE_7D_FREE", cls.min_7d_free),
        )

    def allows(
        self,
        utilization_5h: float | None,
        reset_5h: dt.datetime | None,
        utilization_7d: float | None,
        reset_7d: dt.datetime | None,
        at: dt.datetime,
    ) -> bool:
        if not windows_measured(utilization_5h, utilization_7d):
            return False
        free_5h = headroom_at(utilization_5h, reset_5h, at)[0]
        free_7d = headroom_at(utilization_7d, reset_7d, at)[0]
        return free_5h >= self.min_5h_free and free_7d >= self.min_7d_free
