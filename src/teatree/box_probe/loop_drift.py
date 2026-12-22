"""Which loops the shipped preset runs but the box's stored preset holds off, and which of those are past due."""

import datetime as dt
from dataclasses import dataclass

from teatree.boot.fleet_split import held_by_the_deploy
from teatree.core.models import Loop
from teatree.loops.enable_verdict import EnablePlanes
from teatree.loops.live import build_report
from teatree.loops.preset_seed import default_preset_specs


@dataclass(frozen=True, slots=True)
class DriftedLoops:
    posture: str
    names: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class OrderedOff:
    name: str
    reason: str
    set_at: dt.datetime | None
    expected_lift_at: dt.datetime | None
    needs_reminder: bool


def _shipped_to_run(planes: EnablePlanes) -> set[str]:
    posture = planes.resolved.name
    shipped = next((spec.entries for spec in default_preset_specs() if spec.name == posture), {})
    live = set(Loop.objects.values_list("name", flat=True))
    return {name for name, runs in shipped.items() if runs and name in live}


def drifted_loops(planes: EnablePlanes) -> DriftedLoops:
    names = sorted(
        name
        for name in _shipped_to_run(planes)
        if name not in planes.held and name not in planes.manual and not planes.admits(name)
    )
    return DriftedLoops(planes.resolved.name, tuple(names))


def ordered_off_loops(planes: EnablePlanes, now: dt.datetime) -> tuple[OrderedOff, ...]:
    """Read each manual pause and whether its deadline and loop cadence allow a reminder.

    A loop the deploy's own configuration holds off is nobody's order: there is nothing to confirm or to lift.
    """
    names = [name for name in _shipped_to_run(planes) if planes.manual.get(name) is False and name not in planes.held]
    paused = Loop.objects.filter(name__in=names).order_by("name")
    orders = [row for row in paused if not held_by_the_deploy(row.name, row.override_reason)]
    eligible = tuple(
        row.name for row in orders if row.override_expected_lift_at is None or row.override_expected_lift_at <= now
    )
    reminders = set(past_due(eligible, now)) if eligible else set()
    return tuple(
        OrderedOff(
            row.name, row.override_reason, row.override_set_at, row.override_expected_lift_at, row.name in reminders
        )
        for row in orders
    )


def past_due(names: tuple[str, ...], now: dt.datetime) -> tuple[str, ...]:
    entries = {entry.name: entry for entry in build_report().mini_loops}
    return tuple(
        name
        for name in names
        if (entry := entries.get(name)) is not None
        and (entry.last_fired_at is None or now - entry.last_fired_at > dt.timedelta(seconds=entry.cadence_seconds))
    )


def ordered_off_past_due(planes: EnablePlanes, now: dt.datetime) -> tuple[OrderedOff, ...]:
    return tuple(order for order in ordered_off_loops(planes, now) if order.needs_reminder)
