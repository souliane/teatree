"""Read model for the schedule + preset editor page.

Renders the two normal handles — which schedule is active and which preset it
selects — plus the loop-by-preset matrix and the open preset's management forms.
Nothing here recomputes an admission verdict; the effective verdict and its deciding
layer come from :mod:`teatree.loops.preset_status`, the same resolver
``t3 loop preset show`` prints.
"""

from dataclasses import dataclass
from urllib.parse import urlencode

from teatree.core.mode_resolution import resolve_active_mode
from teatree.core.models import Loop, Mode, ModeSchedule, ModeScheduleSlot
from teatree.dash.loop_control import MODE_SWITCH_AUTO
from teatree.dash.loop_matrix import LoopCell, LoopMatrix, LoopMatrixRow, build_loop_matrix
from teatree.loops.plain_words import preset_title
from teatree.loops.preset_admin import PresetReferrers, preset_referrers
from teatree.loops.preset_status import PresetSummary, active_line
from teatree.loops.schedule_editing import active_schedule_name
from teatree.loops.shipped_guard import is_shipped, shipped_delete_phrase

WEEKDAY_LABELS: tuple[str, ...] = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


@dataclass(frozen=True, slots=True)
class PresetCard:
    """The open preset tab — what its description, rename and delete forms need."""

    name: str
    description: str
    active: bool
    referrers: PresetReferrers
    #: A shipped preset deletes only against a typed phrase naming what stops.
    delete_phrase: str = ""

    @property
    def note(self) -> str:
        return "active" if self.active else ""


@dataclass(frozen=True, slots=True)
class SlotRow:
    """One schedule slot — the weekdays and wall-clock start that select a preset."""

    slot_id: int
    days: tuple[int, ...]
    start_time: str
    preset_name: str

    @property
    def days_label(self) -> str:
        return ", ".join(WEEKDAY_LABELS[day] for day in self.days)


@dataclass(frozen=True, slots=True)
class ScheduleCard:
    """One weekly calendar — its timezone, whether it governs, and its ordered slots."""

    name: str
    description: str
    timezone_label: str
    active: bool
    slots: tuple[SlotRow, ...]
    delete_phrase: str = ""


@dataclass(frozen=True, slots=True)
class PresetTab:
    """A preset as the tab strip, the switch buttons and the slot picker need it: name + active.

    Deliberately NOT a :class:`PresetCard`. A card carries a ``preset_referrers`` read;
    building one per preset to render a single open tab put a per-preset multiplier on
    every page load.
    """

    name: str
    active: bool


@dataclass(frozen=True, slots=True)
class PresetEditorView:
    """Everything the editor page renders: preset tabs, the open card, the matrix, schedules, live handles."""

    presets: tuple[PresetTab, ...]
    schedules: tuple[ScheduleCard, ...]
    active_preset: PresetSummary
    active_schedule: str
    selected_preset: str
    selected_card: PresetCard | None = None
    matrix: LoopMatrix | None = None
    weekdays: tuple[tuple[int, str], ...] = tuple(enumerate(WEEKDAY_LABELS))

    @property
    def preset_choices(self) -> tuple[tuple[str, str], ...]:
        return tuple((tab.name, preset_title(tab.name)) for tab in self.presets)

    @property
    def preset_switch_options(self) -> tuple[tuple[str, str], ...]:
        return (*self.preset_choices, (MODE_SWITCH_AUTO, preset_title(MODE_SWITCH_AUTO)))

    @property
    def schedule_options(self) -> tuple[tuple[str, str], ...]:
        return (*((card.name, card.name) for card in self.schedules), ("none", "none"))

    @property
    def switches(self) -> tuple[tuple[LoopMatrixRow, LoopCell], ...]:
        return self.matrix.switches(self.selected_preset) if self.matrix is not None else ()

    @property
    def week(self) -> "ScheduleCard | None":
        """The schedule that decides now."""
        return next((card for card in self.schedules if card.active), None)

    @property
    def preset_tabs(self) -> tuple[tuple[str, str, bool], ...]:
        """``(label, href, current)`` for the preset tabs."""
        return tuple(
            (preset_title(tab.name), f"?{urlencode({'preset': tab.name})}", tab.name == self.selected_preset)
            for tab in self.presets
        )


def build_preset_editor(*, selected: str = "") -> PresetEditorView:
    """The whole editor read model, with *selected* naming the open preset tab."""
    summary = active_line(resolve_active_mode())
    active_name = summary.name
    presets = _presets()
    loops = tuple(Loop.objects.all())
    tabs = tuple(PresetTab(name=preset.name, active=preset.name == active_name) for preset in presets)
    open_name = _selected_name(selected, tabs)
    open_preset = next((preset for preset in presets if preset.name == open_name), None)
    return PresetEditorView(
        presets=tabs,
        schedules=_schedule_cards(),
        active_preset=summary,
        active_schedule=active_schedule_name(),
        selected_preset=open_name,
        selected_card=_preset_card(open_preset, active_name=active_name) if open_preset is not None else None,
        matrix=build_loop_matrix(presets, loops),
    )


def _presets() -> list[Mode]:
    return list(Mode.objects.all())


def _preset_card(preset: Mode, *, active_name: str) -> PresetCard:
    return PresetCard(
        name=preset.name,
        description=preset.description,
        active=preset.name == active_name,
        referrers=preset_referrers(preset.name),
        delete_phrase=shipped_delete_phrase(preset.name) if is_shipped("preset", preset.name) else "",
    )


def _schedule_cards() -> tuple[ScheduleCard, ...]:
    active = active_schedule_name()
    slots_by_schedule: dict[int, list[SlotRow]] = {}
    for slot in ModeScheduleSlot.objects.all():
        slots_by_schedule.setdefault(slot.schedule_id, []).append(_slot_row(slot))
    return tuple(
        ScheduleCard(
            name=schedule.name,
            description=schedule.description,
            timezone_label=schedule.timezone_label,
            active=schedule.name == active,
            slots=tuple(slots_by_schedule.get(schedule.pk, ())),
            delete_phrase=shipped_delete_phrase(schedule.name) if is_shipped("schedule", schedule.name) else "",
        )
        for schedule in ModeSchedule.objects.all()
    )


def _slot_row(slot: ModeScheduleSlot) -> SlotRow:
    return SlotRow(
        slot_id=slot.pk,
        days=tuple(sorted(slot.weekdays)),
        start_time=slot.start_time.strftime("%H:%M"),
        preset_name=slot.preset_name,
    )


def _selected_name(selected: str, tabs: tuple[PresetTab, ...]) -> str:
    """The open tab: the requested preset, else the active one, else the first."""
    names = [tab.name for tab in tabs]
    if selected in names:
        return selected
    active = next((tab.name for tab in tabs if tab.active), "")
    return active or (names[0] if names else "")


__all__ = [
    "WEEKDAY_LABELS",
    "PresetCard",
    "PresetEditorView",
    "PresetTab",
    "ScheduleCard",
    "SlotRow",
    "build_preset_editor",
]
