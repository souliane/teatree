"""Weekly-schedule writes — the active calendar and its slots.

The L2 calendar half of the preset control surface: which schedule governs
(``active_loop_schedule``) and the slots that select a preset from a wall-clock
start on a set of weekdays. Shares :class:`PresetEditError` and the preset lookup
with :mod:`teatree.loops.preset_editing`, so a slot can never name a preset that
does not exist.
"""

import datetime as dt
from dataclasses import dataclass
from typing import Final

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import QuerySet

from teatree.core.mode_resolution import default_mode_name
from teatree.core.models import ConfigSetting, Mode, ModeSchedule, ModeScheduleSlot
from teatree.core.models.config_setting import GLOBAL_SCOPE
from teatree.core.models.mode_shape import switch_refusal
from teatree.loop.preset_resolution import ACTIVE_SCHEDULE_SETTING
from teatree.loops.preset_editing import PresetEditError, require_preset
from teatree.loops.shipped_guard import require_shipped_delete_confirm

_MAX_WEEKDAY: Final = 6


@dataclass(frozen=True, slots=True)
class SlotSpec:
    """One schedule slot's validated payload — weekdays, wall-clock start, preset."""

    days: tuple[int, ...]
    start_time: dt.time
    preset_name: str


def active_schedule_name() -> str:
    """The active schedule's name, or ``""`` when no L2 calendar governs."""
    raw = ConfigSetting.objects.get_effective(ACTIVE_SCHEDULE_SETTING)
    return raw.strip() if isinstance(raw, str) else ""


def create_schedule(name: str, *, description: str = "") -> ModeSchedule:
    """Create an empty calendar without activating it or changing any existing slots."""
    schedule = ModeSchedule(name=name.strip(), description=description)
    _save_schedule(schedule)
    return schedule


def rename_schedule(name: str, new_name: str) -> ModeSchedule:
    """Rename the calendar and its active-setting references in one transaction, retaining every slot."""
    with transaction.atomic():
        schedule = _require_schedule(name, queryset=ModeSchedule.objects.select_for_update())
        schedule.name = new_name.strip()
        _save_schedule(schedule, update_fields=("name", "updated_at"))
        if schedule.name != name:
            scopes = set(
                ConfigSetting.objects.select_for_update()
                .filter(key=ACTIVE_SCHEDULE_SETTING, value=name)
                .values_list("scope", flat=True)
            )
            if active_schedule_name() == name:
                scopes.add(GLOBAL_SCOPE)
            for scope in scopes:
                ConfigSetting.objects.set_value(ACTIVE_SCHEDULE_SETTING, schedule.name, scope=scope)
    return schedule


def _save_schedule(schedule: ModeSchedule, *, update_fields: tuple[str, ...] | None = None) -> None:
    if schedule.name == "none":
        msg = "schedule name 'none' is reserved for clearing the active calendar"
        raise PresetEditError(msg)
    try:
        schedule.full_clean()
        with transaction.atomic():
            schedule.save(update_fields=update_fields)
    except ValidationError as exc:
        raise PresetEditError(" ".join(exc.messages)) from exc
    except IntegrityError as exc:
        msg = f"schedule {schedule.name!r} already exists"
        raise PresetEditError(msg) from exc


def set_active_schedule(name: str) -> None:
    """Activate *name* — the single ``active_loop_schedule`` write that switches calendars."""
    schedule = ModeSchedule.objects.filter(name=name).first()
    if schedule is None:
        msg = f"no schedule named {name!r}"
        raise PresetEditError(msg)
    names = {slot.preset_name for slot in schedule.slots.all()}
    _refuse_consuming({*names, default_mode_name()}, switch=f"Activating schedule {name}")
    ConfigSetting.objects.set_value(ACTIVE_SCHEDULE_SETTING, name)


def clear_active_schedule() -> bool:
    """Clear the active schedule so no L2 layer applies, refusing when the default mode only consumes disk."""
    _refuse_consuming({default_mode_name()}, switch="Clearing the active schedule")
    return ConfigSetting.objects.clear(ACTIVE_SCHEDULE_SETTING)


def upsert_schedule_slot(
    schedule_name: str,
    *,
    slot_id: int | None = None,
    days: list[int] | tuple[int, ...],
    start_time: str,
    preset_name: str,
) -> ModeScheduleSlot:
    """Create or update one slot of *schedule_name* from validated inputs."""
    schedule = _require_schedule(schedule_name)
    spec = _validated_slot(days, start_time, preset_name)
    slot_switch = f"A slot of {schedule_name}"
    if refusal := switch_refusal(Mode.objects.filter(name=spec.preset_name), switch=slot_switch):
        raise PresetEditError(refusal)
    if slot_id is None:
        return ModeScheduleSlot.objects.create(
            schedule=schedule, days=list(spec.days), start_time=spec.start_time, preset_name=spec.preset_name
        )
    slot = _require_slot(schedule, slot_id)
    slot.days = list(spec.days)
    slot.start_time = spec.start_time
    slot.preset_name = spec.preset_name
    slot.save(update_fields=["days", "start_time", "preset_name"])
    return slot


def delete_schedule_slot(schedule_name: str, slot_id: int) -> None:
    """Remove one slot from *schedule_name*, refusing a slot owned by another schedule."""
    schedule = _require_schedule(schedule_name)
    slot = _require_slot(schedule, slot_id)
    if active_schedule_name() == schedule_name:
        remaining = {other.preset_name for other in schedule.slots.exclude(pk=slot.pk)}
        _refuse_consuming({*remaining, default_mode_name()}, switch=f"Removing a slot of {schedule_name}")
    slot.delete()


def _refuse_consuming(names: set[str], *, switch: str) -> None:
    if refusal := switch_refusal(Mode.objects.filter(name__in=names), switch=switch):
        raise PresetEditError(refusal)


def delete_schedule(name: str, *, confirm: str = "") -> None:
    """Delete a whole calendar and its slots, requiring the typed phrase when it ships.

    The ACTIVE calendar is refused outright whatever phrase is typed — deleting it would
    leave ``active_loop_schedule`` naming nothing, so no hour of the week picks a preset.
    Switch calendars first (``t3 loop schedule set-active``) or clear the pin.
    """
    schedule = _require_schedule(name)
    if active_schedule_name() == name:
        msg = f"cannot delete schedule {name!r} — it is the active calendar; set another active first"
        raise PresetEditError(msg)
    require_shipped_delete_confirm("schedule", name, confirm)
    schedule.delete()


def _validated_slot(days: list[int] | tuple[int, ...], start_time: str, preset_name: str) -> SlotSpec:
    weekdays = tuple(sorted({int(day) for day in days if isinstance(day, int)}))
    if not weekdays or any(day < 0 or day > _MAX_WEEKDAY for day in weekdays):
        msg = f"invalid weekdays {list(days)!r}; use Mon=0..Sun=6, at least one"
        raise PresetEditError(msg)
    require_preset(preset_name)
    return SlotSpec(days=weekdays, start_time=_parse_hhmm(start_time), preset_name=preset_name)


def _parse_hhmm(raw: str) -> dt.time:
    value = raw.strip()
    try:
        parsed = dt.time.fromisoformat(value)
    except ValueError as exc:
        msg = f"invalid start time {raw!r}; use HH:MM"
        raise PresetEditError(msg) from exc
    if value != parsed.strftime("%H:%M"):
        msg = f"invalid start time {raw!r}; use HH:MM"
        raise PresetEditError(msg)
    return parsed


def _require_schedule(name: str, *, queryset: QuerySet[ModeSchedule] | None = None) -> ModeSchedule:
    schedules = ModeSchedule.objects.all() if queryset is None else queryset
    schedule = schedules.filter(name=name).first()
    if schedule is None:
        msg = f"no schedule named {name!r}"
        raise PresetEditError(msg)
    return schedule


def _require_slot(schedule: ModeSchedule, slot_id: int) -> ModeScheduleSlot:
    slot = ModeScheduleSlot.objects.filter(pk=slot_id, schedule=schedule).first()
    if slot is None:
        msg = f"schedule {schedule.name!r} has no slot {slot_id}"
        raise PresetEditError(msg)
    return slot


__all__ = [
    "SlotSpec",
    "active_schedule_name",
    "clear_active_schedule",
    "create_schedule",
    "delete_schedule",
    "delete_schedule_slot",
    "rename_schedule",
    "set_active_schedule",
    "upsert_schedule_slot",
]
