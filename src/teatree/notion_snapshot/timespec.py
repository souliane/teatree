"""Resolve a ``--since`` / ``--until`` argument to one instant.

Three forms, because all three are what someone actually types when asking what
changed: an ISO-8601 stamp, an age (``2d``), and a past weekday (``tuesday
12:00``). A weekday resolves BACKWARDS — "tuesday" in a question about what
changed can only mean the one that already happened.
"""

import re
from datetime import UTC, datetime, timedelta

from teatree.notion_snapshot.report import DiffWindow

_AGE = re.compile(r"^(?P<count>\d+)\s*(?P<unit>m|h|d|w)$", re.IGNORECASE)
_WEEKDAY = re.compile(
    r"^(?P<day>monday|tuesday|wednesday|thursday|friday|saturday|sunday)"
    r"(?:\s+(?P<hour>\d{1,2}):(?P<minute>\d{2}))?$",
    re.IGNORECASE,
)
_UNIT_MINUTES = {"m": 1, "h": 60, "d": 60 * 24, "w": 60 * 24 * 7}
_WEEKDAY_INDEX = {
    "monday": 0,
    "tuesday": 1,
    "wednesday": 2,
    "thursday": 3,
    "friday": 4,
    "saturday": 5,
    "sunday": 6,
}
_DAYS_IN_WEEK = 7

ACCEPTED_FORMS = (
    "an ISO-8601 stamp (2026-08-11, 2026-08-11T12:00, 2026-08-11T12:00+02:00), "
    "an age (90m, 36h, 2d, 3w), or a past weekday (tuesday, 'tuesday 12:00')"
)


class TimeSpecError(ValueError):
    """The argument is not one of the three accepted forms."""


def resolve_window(since: str, until: str, *, nearest: bool) -> DiffWindow:
    """Resolve both endpoints against one local clock before reading capture history."""
    now = datetime.now(UTC).astimezone()
    if not since.strip():
        msg = "--since is required to establish the start of the snapshot window."
        raise TimeSpecError(msg)
    start = _endpoint(since, now, "--since")
    end = _endpoint(until, now, "--until") if until.strip() else None
    if end is not None and end.astimezone(UTC) < start.astimezone(UTC):
        msg = "--until falls before --since."
        raise TimeSpecError(msg)
    return DiffWindow(since=start, until=end, nearest=nearest)


def _endpoint(spec: str, now: datetime, flag: str) -> datetime:
    try:
        return resolve_instant(spec, now=now, local_calendar=True)
    except TimeSpecError as exc:
        msg = f"{flag}: {exc}"
        raise TimeSpecError(msg) from exc


def resolve_instant(spec: str, *, now: datetime, local_calendar: bool = False) -> datetime:
    """Return the timezone-aware instant *spec* names, relative to *now*."""
    text = spec.strip()
    if not text:
        msg = f"empty time argument; expected {ACCEPTED_FORMS}"
        raise TimeSpecError(msg)
    try:
        elapsed = _resolve_age(text, now)
        if elapsed is not None:
            return elapsed.astimezone() if local_calendar else elapsed
        calendar = now.replace(tzinfo=None) if local_calendar else now
        resolved = _resolve_weekday(text, calendar) or _resolve_iso(text, calendar)
        if resolved is not None:
            return _calendar_instant(resolved)
    except TimeSpecError:
        raise
    except (OverflowError, ValueError) as exc:
        msg = f"Time argument {spec!r} is outside the supported range."
        raise TimeSpecError(msg) from exc
    msg = f"cannot read {spec!r} as a time; expected {ACCEPTED_FORMS}"
    raise TimeSpecError(msg)


def _calendar_instant(value: datetime) -> datetime:
    """Accept a wall time only if one UTC instant maps back to it."""
    wall = value.replace(tzinfo=None)
    matches = {}
    for fold in (0, 1):
        instant = value.replace(fold=fold).astimezone(UTC)
        local = instant.astimezone(value.tzinfo)
        if local.replace(tzinfo=None) == wall:
            matches[instant] = local
    if len(matches) != 1:
        msg = f"{wall.isoformat()} is missing or ambiguous in this time zone. Specify a UTC offset."
        raise TimeSpecError(msg)
    return next(iter(matches.values()))


def _resolve_age(text: str, now: datetime) -> datetime | None:
    match = _AGE.match(text)
    if match is None:
        return None
    minutes = int(match.group("count")) * _UNIT_MINUTES[match.group("unit").lower()]
    return (now.astimezone(UTC) - timedelta(minutes=minutes)).astimezone(now.tzinfo)


def _resolve_weekday(text: str, now: datetime) -> datetime | None:
    match = _WEEKDAY.match(text)
    if match is None:
        return None
    hour = int(match.group("hour") or 0)
    minute = int(match.group("minute") or 0)
    target = _WEEKDAY_INDEX[match.group("day").lower()]
    candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0) - timedelta(
        days=(now.weekday() - target) % _DAYS_IN_WEEK
    )
    return candidate if candidate <= now else candidate - timedelta(days=_DAYS_IN_WEEK)


def _resolve_iso(text: str, now: datetime) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=now.tzinfo)
