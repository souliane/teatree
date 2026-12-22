"""Preset ENTRY edits and activation — one write seam for the CLI and the dashboard.

The tri-state per-loop opinion and the L3 activation live here; the preset
lifecycle (create / rename / delete / metadata) is
:mod:`teatree.loops.preset_admin` and the weekly calendar is
:mod:`teatree.loops.schedule_editing`. All three are the seams the
``t3 loop preset …`` / ``t3 loop schedule …`` commands and the dashboard editor
share, so the two surfaces can never diverge on validation or on what a write means.

A preset entry is ``True`` (runs) or ``False`` (does not), for EVERY live loop —
there is no absent tier to inherit from. Every edit is folded through
:func:`teatree.core.models.preset_totality.totalized_entries`, so a row an older teatree left
partial is repaired by the next write rather than locking the operator out of it.

One shape is refused outright, judged on the RESULTING mask so a row written before the
guard cannot be extended into it by an unrelated edit: admitting
:data:`teatree.core.models.mode_shape.BACKUP_LOOP` while every
:data:`teatree.core.models.mode_shape.DISK_RECLAIM_LOOPS` loop is quiet — the box then keeps
writing backups with nothing left that can free the space. No preset is exempt, because
keeping the reclaim loop up while the writer runs is not a posture, it is arithmetic.

Because both surfaces fold their edits here, neither can write that shape.
"""

import datetime as dt
from collections.abc import Mapping
from typing import Final

from django.db import transaction

from teatree.core.colleague_actions import ALL_ACTIONS, COLLEAGUE_ACTIONS, unknown_action_names
from teatree.core.mode_resolution import clear_mode_override, reject_unattended_posture_write, set_mode_override
from teatree.core.models import Mode
from teatree.core.models.mode_shape import backup_without_reclaim
from teatree.core.models.preset_totality import live_loop_names, totalized_entries

#: The two values a preset entry can be set to.
ENTRY_ON: Final = "on"
ENTRY_OFF: Final = "off"
ENTRY_STATES: Final[tuple[str, str]] = (ENTRY_ON, ENTRY_OFF)

_ENTRY_BOOLS: Final[dict[str, bool]] = {ENTRY_ON: True, ENTRY_OFF: False}

#: The two verbs a colleague-action edit takes.
ACTION_ALLOW: Final = "allow"
ACTION_HOLD: Final = "hold"


class PresetEditError(ValueError):
    """A preset/schedule write named an unknown target or carried an invalid value."""


class BackupWithoutReclaimError(PresetEditError):
    """A mask edit that would keep the backup writing with nothing left to free the disk."""

    def __init__(self, preset_name: str, quieted_reclaim: tuple[str, ...], detail: str) -> None:
        super().__init__(f"preset {preset_name!r} {detail}")
        self.plain = (
            f"Not changed: preset {preset_name} keeps db_backup on, and a preset that backs up must keep "
            f"{' or '.join(quieted_reclaim)} on so something can free the disk the backups fill. "
            "Turn one of them on first, or turn db_backup off."
        )


def require_preset(name: str, *, for_update: bool = False) -> Mode:
    """The preset row named *name*, refusing when it does not exist; locked to the transaction's end for an edit."""
    if for_update:
        with transaction.atomic():
            preset = Mode.objects.select_for_update().filter(name=name).first()
    else:
        preset = Mode.objects.by_name(name)
    if preset is None:
        msg = f"no preset named {name!r}"
        raise PresetEditError(msg)
    return preset


def entry_state_of(preset: Mode, loop_name: str) -> str:
    """The token for *loop_name* — ``on`` / ``off``."""
    return ENTRY_ON if preset.state_for(loop_name) else ENTRY_OFF


def refuse_unrelieved_backup(preset_name: str, entries: Mapping[str, object]) -> None:
    """Refuse a mask that keeps the backup writing with every reclaim loop quiet.

    The whole RESULTING mask is judged rather than the edit alone, so a row written before
    this guard cannot be carried forward into the shape by an unrelated edit.
    """
    consuming = backup_without_reclaim(entries)
    if consuming is not None:
        raise BackupWithoutReclaimError(preset_name, consuming.quieted_reclaim, consuming.detail)


def apply_entry_edits(entries: object, edits: list[str], *, preset_name: str) -> dict[str, bool]:
    """Fold ``inbox=on`` / ``review=off`` edits into *entries*, totalized over every live loop."""
    names = live_loop_names()
    updated = totalized_entries(entries, loop_names=names)
    for edit in edits:
        loop_name, _, raw = edit.partition("=")
        name = loop_name.strip()
        value = raw.strip().lower()
        if not name or value not in ENTRY_STATES:
            msg = f"invalid --set {edit!r}; use <loop>=on|off"
            raise ValueError(msg)
        if name not in names:
            msg = f"no loop named {name!r}"
            raise PresetEditError(msg)
        updated[name] = _ENTRY_BOOLS[value]
    refuse_unrelieved_backup(preset_name, updated)
    return updated


def apply_action_edits(allowed: object, edits: list[str]) -> list[str]:
    """Apply ``review_nag_post=allow`` / ``*=hold`` edits to the allow-list *allowed* in the order given.

    An unknown name refuses the whole edit. Holding one action of a list that allows every action
    (``*``) replaces ``*`` with every other registered name, so posts in the owner's name are held
    from then on; ``*=hold`` drops ``*`` alone.
    """
    current = [name for name in allowed if isinstance(name, str)] if isinstance(allowed, list) else []
    steps = [_action_edit(edit) for edit in edits]
    if unknown := unknown_action_names(name for name, _ in steps):
        msg = f"unknown colleague actions: {', '.join(unknown)}; `t3 loop preset show <name>` lists them"
        raise PresetEditError(msg)
    for name, verb in steps:
        if verb == ACTION_ALLOW:
            current = current if name in current else [*current, name]
        elif name == ALL_ACTIONS or ALL_ACTIONS not in current:
            current = [held for held in current if held != name]
        else:
            current = [action.name for action in COLLEAGUE_ACTIONS if action.name != name]
    return current


def _action_edit(edit: str) -> tuple[str, str]:
    raw_name, _, raw_verb = edit.partition("=")
    name, verb = raw_name.strip(), raw_verb.strip().lower()
    if not name or verb not in {ACTION_ALLOW, ACTION_HOLD}:
        msg = f"invalid --action {edit!r}; use <colleague action>=allow|hold"
        raise PresetEditError(msg)
    return name, verb


def set_preset_entry(preset_name: str, loop_name: str, value: str) -> Mode:
    """Set one loop's opinion on *preset_name* and persist it.

    ``entries`` is ONE JSON map holding every loop's opinion, so a bare
    read-modify-write lets the CLI and the dashboard editor silently drop each other's
    edit to a different loop. The re-read happens inside the transaction under the preset's
    row lock, so the second writer reads the map the first already wrote.
    """
    state = value.strip().lower()
    if state not in ENTRY_STATES:
        msg = f"invalid entry value {value!r}; use on|off"
        raise PresetEditError(msg)
    with transaction.atomic():
        preset = require_preset(preset_name, for_update=True)
        preset.entries = apply_entry_edits(preset.entries, [f"{loop_name}={state}"], preset_name=preset.name)
        preset.save(update_fields=["entries", "updated_at"])
    return preset


def set_preset_action(preset_name: str, action: str, verb: str) -> Mode:
    """Allow or hold one colleague action on *preset_name* — the ``--action <name>=allow|hold`` write."""
    with transaction.atomic():
        preset = require_preset(preset_name, for_update=True)
        allowed = apply_action_edits(preset.allowed_actions, [f"{action}={verb}"])
        reject_unattended_posture_write(f"editing the colleague actions of preset {preset_name!r}", authorized_by="")
        preset.allowed_actions = allowed
        preset.save(update_fields=["allowed_actions", "updated_at"])
    return preset


def activate_preset(name: str, *, reason: str, expected_lift_at: dt.datetime | None = None) -> None:
    """Activate *name* as the manual override through the mode-override chokepoint.

    It holds until someone clears it; *expected_lift_at* is advisory.
    """
    require_preset(name)
    set_mode_override(name, reason=reason, expected_lift_at=expected_lift_at)


def clear_preset_override() -> bool:
    """Clear the manual override so the active schedule decides again."""
    return clear_mode_override()


__all__ = [
    "ENTRY_OFF",
    "ENTRY_ON",
    "ENTRY_STATES",
    "BackupWithoutReclaimError",
    "PresetEditError",
    "activate_preset",
    "apply_entry_edits",
    "clear_preset_override",
    "entry_state_of",
    "refuse_unrelieved_backup",
    "require_preset",
    "set_preset_action",
    "set_preset_entry",
]
