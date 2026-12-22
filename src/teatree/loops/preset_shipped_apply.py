"""Set a stored preset to what ``defaults.toml`` ships for it — an explicit step, never part of a seed or a deploy.

The seed only creates a missing preset, so a box keeps every preset row as someone left it.
``t3 loop preset apply-shipped`` is the one way to bring a stored row onto the shipped
``[loop_presets]`` column and ``[modes.<name>] allowed_actions``. It writes through the same
seams as ``t3 loop preset edit``, so it refuses the same shapes, and applying it twice changes
nothing the second time.
"""

from dataclasses import dataclass

from django.db import transaction

from teatree.core.colleague_actions import ALL_ACTIONS, COLLEAGUE_ACTIONS, unknown_action_names
from teatree.core.mode_resolution import reject_unattended_posture_write
from teatree.core.models import Mode
from teatree.core.models.preset_totality import live_loop_names, totalized_entries
from teatree.loops.preset_editing import ENTRY_OFF, ENTRY_ON, PresetEditError, apply_entry_edits, require_preset
from teatree.loops.preset_seed import PresetSpec, default_preset_specs

_STATE = {True: ENTRY_ON, False: ENTRY_OFF}
_VERB = {True: "allow", False: "hold"}


@dataclass(frozen=True, slots=True)
class ShippedApply:
    """What applying the shipped values to one preset changes (or changed): one line per loop and action."""

    preset: str
    loops: tuple[str, ...]
    actions: tuple[str, ...]

    @property
    def changed(self) -> bool:
        return bool(self.loops or self.actions)


def shipped_preset_names() -> list[str]:
    return [spec.name for spec in default_preset_specs()]


def loops_apply_shipped_switches_on() -> dict[str, tuple[str, ...]]:
    """Per stored shipped preset, the loops it holds off that applying the shipped values would switch on."""
    names = live_loop_names()
    stored = {mode.name: totalized_entries(mode.entries, loop_names=names) for mode in Mode.objects.all()}
    switched_on = {
        spec.name: tuple(loop for loop, on in stored[spec.name].items() if not on and spec.entries.get(loop) is True)
        for spec in default_preset_specs()
        if spec.name in stored
    }
    return {preset: loops for preset, loops in switched_on.items() if loops}


def apply_shipped_presets(names: list[str], *, dry_run: bool = False) -> list[ShippedApply]:
    """Set every preset in *names* to what ships for it, all or none: every name is checked before any write."""
    for name in names:
        _shipped_spec(name)
        require_preset(name)
    with transaction.atomic():
        return [apply_shipped_preset(name, dry_run=dry_run) for name in names]


def apply_shipped_preset(name: str, *, dry_run: bool = False) -> ShippedApply:
    """Set preset *name* to its shipped loop states and colleague actions; under *dry_run* only report."""
    spec = _shipped_spec(name)
    with transaction.atomic():
        preset = require_preset(name)
        names = live_loop_names()
        stored = totalized_entries(preset.entries, loop_names=names)
        edits = [f"{loop}={ENTRY_ON if spec.entries.get(loop) is True else ENTRY_OFF}" for loop in sorted(names)]
        entries = apply_entry_edits(preset.entries, edits, preset_name=preset.name)
        current = preset.allowed_actions if isinstance(preset.allowed_actions, list) else []
        result = ShippedApply(
            preset=name,
            loops=tuple(
                f"{loop}: {_STATE[stored[loop]]} -> {_STATE[on]}" for loop, on in entries.items() if on != stored[loop]
            ),
            actions=_action_changes(current, list(spec.allowed_actions)),
        )
        if dry_run or not result.changed:
            return result
        if result.actions:
            reject_unattended_posture_write(
                f"applying the shipped colleague actions of preset {name!r}", authorized_by=""
            )
        preset.entries, preset.allowed_actions = entries, list(spec.allowed_actions)
        preset.save(update_fields=["entries", "allowed_actions", "updated_at"])
    return result


def _shipped_spec(name: str) -> PresetSpec:
    spec = next((spec for spec in default_preset_specs() if spec.name == name), None)
    if spec is None:
        msg = f"no shipped preset named {name!r}; shipped: {', '.join(shipped_preset_names())}"
        raise PresetEditError(msg)
    if unknown := unknown_action_names(spec.allowed_actions):
        msg = f"the shipped preset {name!r} names unknown colleague actions: {', '.join(unknown)}"
        raise PresetEditError(msg)
    return spec


def _action_changes(current: list[str], shipped: list[str]) -> tuple[str, ...]:
    return tuple(
        f"{action}: {_VERB[action in current]} -> {_VERB[action in shipped]}"
        for action in (ALL_ACTIONS, *(entry.name for entry in COLLEAGUE_ACTIONS))
        if (action in current) != (action in shipped)
    )
