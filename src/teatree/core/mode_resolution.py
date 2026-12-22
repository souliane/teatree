"""The unified operating-mode resolver — one reader for the merged Mode.

A :class:`~teatree.core.models.Mode` is a pure per-loop on/off table, and this module
resolves the single active one every consumer reads.

The precedence chain reuses the DB override/schedule resolver that already backs presets
— :func:`teatree.loop.preset_resolution.resolve_active_preset` (manual
:class:`ModeOverride` row → active-schedule slot) — and adds the configured
``default_mode`` beneath it when neither governs. Three layers, all of them durable
writes or a calendar: what runs is decided top-down and nothing moves it sideways.

Typing in a session never decides which loops run: an arm raised by a keystroke and
lowered by its mere absence flips with no observable event, so no chokepoint could keep
a decision persisted under one side of it correct.

Fail-open: any resolution error degrades to a safe default mode with a WARNING, so a
broken mode config can never brick the loop fleet.
"""

import datetime as dt
import logging
from dataclasses import dataclass
from importlib import import_module
from typing import TYPE_CHECKING

from django.core.exceptions import ValidationError
from django.utils import timezone

from teatree.core.colleague_actions import ALL_ACTIONS, COLLEAGUE_PR_REVIEW
from teatree.core.session_identity import is_unattended_unauthorized_write
from teatree.loop.preset_resolution import resolve_preset_resolution, schedule_preset_names
from teatree.personal_actions import is_restricted, within_ceiling
from teatree.request_cache import cached_per_request

if TYPE_CHECKING:
    from teatree.core.models import Mode

logger = logging.getLogger(__name__)

# The default mode when no override / schedule governs: a fresh box with no schedule
# resolves ``present``, so no loop is silently masked off.
DEFAULT_MODE_SETTING = "default_mode"
#: Used only when the setting is unset AND no row of that name exists — the
#: synthesized fallback. Every other consumer resolves by row.
FALLBACK_DEFAULT_MODE = "present"


@dataclass(frozen=True, slots=True)
class ResolvedMode:
    """The active mode plus the layer that decided it and when its tenure ends."""

    mode: "Mode"
    source: str  # "override" | "schedule" | "default"
    until: dt.datetime | None
    #: The human "why this mode governs" the observability surfaces render beside a
    #: per-loop verdict — the schedule slot / override wording, or the default layer
    #: that supplied the mode when no preset did.
    reason: str = ""
    #: Resolution FAILED, so this mode admits every loop. A real row answers for every
    #: loop and an unnamed one reads OFF; a resolution that could not answer at all must
    #: not inherit that, or a broken config would mask the whole fleet instead of failing
    #: open. The one reader is :meth:`state_for`.
    fail_open: bool = False
    #: When a person set the override that governs; ``None`` on every other layer.
    since: dt.datetime | None = None

    @property
    def name(self) -> str:
        return self.mode.name

    def state_for(self, loop_name: str) -> bool:
        """Does the active mode run *loop_name*?"""
        return True if self.fail_open else self.mode.state_for(loop_name)


@cached_per_request
def resolve_active_mode(now: dt.datetime | None = None) -> ResolvedMode:
    """The single active operating mode at *now*.

    Manual override → active-schedule slot → configured default. Fail-open to a
    synthesized default on any error, so a consumer never crashes on a broken config.
    """
    moment = now or timezone.now()
    try:
        return _resolve_active_mode(moment)
    except Exception:
        logger.warning("mode resolution failed — failing open to admitting every loop", exc_info=True)
        return ResolvedMode(
            mode=_synthetic_default_mode(),
            source="default",
            until=None,
            reason="mode resolution failed",
            fail_open=True,
        )


def _resolve_active_mode(now: dt.datetime) -> ResolvedMode:
    resolution = resolve_preset_resolution(now)
    active = resolution.active
    if active is not None:
        return ResolvedMode(
            mode=active.preset, source=active.layer, until=active.until, reason=active.reason, since=active.since
        )
    configured = _mode_by_name(_default_mode_name())
    if configured is None:
        return ResolvedMode(
            mode=_synthetic_default_mode(),
            source="default",
            until=None,
            reason=f"{DEFAULT_MODE_SETTING} names no preset row",
            fail_open=True,
        )
    # A preset resolution that FAILED is not the absence of a preset: falling to the
    # permitting default on it would let an unreadable override speak as the owner.
    return ResolvedMode(
        mode=configured,
        source="default",
        until=None,
        reason="preset resolution failed" if resolution.failed else f"{DEFAULT_MODE_SETTING} setting",
        fail_open=resolution.failed,
    )


def default_mode_name() -> str:
    """The mode that governs when neither an override nor a schedule slot does."""
    return _default_mode_name()


def _default_mode_name() -> str:
    return _setting_name(DEFAULT_MODE_SETTING, FALLBACK_DEFAULT_MODE)


def _setting_name(key: str, fallback: str) -> str:
    from teatree.core.models import ConfigSetting

    raw = ConfigSetting.objects.get_effective(key)
    return raw.strip() if isinstance(raw, str) and raw.strip() else fallback


def _mode_model() -> "type[Mode]":
    """The ``Mode`` model class — the ONE deferred ORM import every mode lookup here shares."""
    from teatree.core.models import Mode

    return Mode


def _mode_by_name(name: str) -> "Mode | None":
    return _mode_model().objects.by_name(name)


def _switch_refusal(modes: "list[Mode]", *, switch: str) -> str:
    return import_module("teatree.core.models.mode_shape").switch_refusal(modes, switch=switch)


class PresetBeyondCeilingError(RuntimeError):
    """The active preset allows every action while this instance's action list refuses that."""


def refuse_a_preset_beyond_the_ceiling(now: dt.datetime | None = None) -> None:
    if not is_restricted():
        return
    resolved = resolve_active_mode(now)
    if not resolved.fail_open and (
        refusal := import_module("teatree.core.models.mode_shape").ceiling_refusal(resolved.mode)
    ):
        raise PresetBeyondCeilingError(refusal)


def reject_unattended_posture_write(transition: str, *, authorized_by: str) -> None:
    """Refuse a posture change the unattended runner makes with nobody authorizing it.

    The posture alone decides the owner's voice, so writing it IS an authorization — the
    same class as a safety-posture config key, and it inherits that key's governance here
    rather than being free because it moved out of the settings table. Clearing is
    governed too: dropping an override exposes whatever schedule or default sits beneath.
    """
    if not is_unattended_unauthorized_write(authorized_by=authorized_by):
        return
    msg = (
        f"{transition} is not an unattended write: the posture decides whether the factory may act under "
        "the owner's identity, so its write IS an authorization. Set it from a session, or pass the "
        "identity that authorized it."
    )
    raise ValidationError(msg)


def set_mode_override(
    name: str, *, reason: str, expected_lift_at: dt.datetime | None = None, authorized_by: str = ""
) -> None:
    """Set the manual mode override to *name* — the single override write chokepoint.

    Every surface routes through here (the ``t3 loop preset use`` CLI and the dash
    switch). It sets the DB ``ModeOverride`` row, which is the ONE source of truth
    every consumer resolves through :func:`resolve_active_mode`.

    Raises :class:`LookupError` when no ``Mode`` row carries *name*, refusing to write
    an override that would silently fall open to base config, and
    :class:`~django.core.exceptions.ValidationError` when an unattended runner names no
    *authorized_by* (see :func:`reject_unattended_posture_write`).
    """
    from teatree.core.models import ModeOverride

    reject_unattended_posture_write(f"the loop preset override {name!r}", authorized_by=authorized_by)
    mode = _mode_by_name(name)
    if mode is None:
        msg = f"unknown mode {name!r} — run `t3 loop preset list` for the defined modes"
        raise LookupError(msg)
    if refusal := _switch_refusal([mode], switch=f"Switching to preset {name}"):
        raise ValidationError(refusal)
    ModeOverride.objects.set_override(name, reason=reason, expected_lift_at=expected_lift_at)


def clear_mode_override(*, authorized_by: str = "") -> bool:
    """Clear the manual mode override so the schedule / default decides again."""
    from teatree.core.models import ModeOverride

    reject_unattended_posture_write("clearing the loop preset override", authorized_by=authorized_by)
    names = sorted({*schedule_preset_names(), _default_mode_name()})
    successors = [mode for name in names if (mode := _mode_by_name(name)) is not None]
    if refusal := _switch_refusal(successors, switch="Handing control back to the schedule"):
        raise ValidationError(refusal)
    return ModeOverride.objects.clear()


def colleague_action_allowed(action: str, now: dt.datetime | None = None, *, when_unreadable: bool = True) -> bool:
    """Is colleague-facing *action* allowed under the active preset? The ONE question every call site asks.

    A selection-time caller keeps the default ``when_unreadable=True``: a broken mode config must
    not stop the factory building its own work. A post in the owner's name passes ``False``: a
    posture we cannot read is not permission to speak as someone else. The instance's action list is the ceiling,
    asked first, so neither a preset nor an unreadable one widens it.
    """
    if not within_ceiling(action):
        return False
    resolved = resolve_active_mode(now)
    if resolved.fail_open:
        return when_unreadable
    return resolved.mode.allows(action)


def colleague_review_held(now: dt.datetime | None = None) -> bool:
    """Is reviewing a colleague's merge request held by the active preset? Selection-time, so it fails open."""
    return not colleague_action_allowed(COLLEAGUE_PR_REVIEW, now)


def unattended_action_held(action: str) -> bool:
    """Is *action* held for the factory's own unattended run? An interactive session is never held."""
    return is_unattended_unauthorized_write(authorized_by="") and not colleague_action_allowed(action)


def owner_voice_forbidden(now: dt.datetime | None = None) -> bool:
    """Is a post in the owner's name held? Only a preset that allows every action lets one out (fail-closed)."""
    return not colleague_action_allowed(ALL_ACTIONS, now, when_unreadable=False)


def _synthetic_default_mode() -> "Mode":
    """An UNSAVED stand-in for a mode that could not be resolved (a fresh DB, a deleted row).

    It carries no entries and is only ever paired with ``fail_open=True``, which is what
    supplies the verdict — the row is there so surfaces have a name to render.
    """
    return _mode_model()(name=FALLBACK_DEFAULT_MODE, entries={})


__all__ = [
    "DEFAULT_MODE_SETTING",
    "FALLBACK_DEFAULT_MODE",
    "PresetBeyondCeilingError",
    "ResolvedMode",
    "clear_mode_override",
    "colleague_action_allowed",
    "colleague_review_held",
    "owner_voice_forbidden",
    "refuse_a_preset_beyond_the_ceiling",
    "reject_unattended_posture_write",
    "resolve_active_mode",
    "set_mode_override",
    "unattended_action_held",
]
