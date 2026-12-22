"""Moments as a page says them: when something was, how long ago, and when it is due."""

import datetime as dt

from django.utils import timezone
from django.utils.formats import date_format
from django.utils.timesince import timesince, timeuntil

_JUST_NOW = dt.timedelta(minutes=1)


def when(moment: dt.datetime | None) -> str:
    """The time of day for today, "yesterday 14:05", else the date with it, in the page's time zone."""
    if moment is None:
        return ""
    local, today = timezone.localtime(moment), timezone.localdate()
    clock = date_format(local, "H:i")
    if local.date() == today:
        return clock
    if local.date() == today - dt.timedelta(days=1):
        return f"yesterday {clock}"
    return f"{date_format(local, 'j M' if local.year == today.year else 'j M Y')} {clock}"


def ago(moment: dt.datetime | None) -> str:
    """How long ago in one unit ("3 minutes ago"), "just now" under a minute, and "never" for no time at all."""
    if moment is None:
        return "never"
    if timezone.now() - moment < _JUST_NOW:
        return "just now"
    return f"{timesince(moment, depth=1)} ago"


def due(moment: dt.datetime | None) -> str:
    """When something runs next in one unit ("in 5 minutes"), "now" once it is due."""
    if moment is None:
        return "not planned"
    if moment - timezone.now() < _JUST_NOW:
        return "now"
    return f"in {timeuntil(moment, depth=1)}"
