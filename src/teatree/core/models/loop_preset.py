"""Loop presets + the manual override row — the read-time mask layer.

A :class:`Mode` is a named, owner-editable, DB-stored loop-state configuration: its
``entries`` map is a TOTAL boolean opinion per loop — every live loop named, ``true`` =
runs, ``false`` = does not. There is no absent tier and nothing to inherit, so what a
preset does is readable from the preset alone. Totality is repaired at every write seam
and refused in :meth:`Mode.clean` (:mod:`teatree.core.models.preset_totality`). Presets
never rewrite ``Loop``/``LoopState`` rows — a preset becomes effective only as a read-time
mask, resolved below a ``LoopState`` hold and the manual override
(:mod:`teatree.loop.preset_resolution`). Loops are referenced **by name** (JSON map keys,
not FKs): a key naming no live loop is dropped at the next write and surfaced by ``t3
doctor``, exactly as :class:`teatree.core.models.loop_state.LoopState` does.

``allowed_actions`` lists the colleague-facing actions (:mod:`teatree.core.colleague_actions`)
the posture lets out. The loop layer reads it at SELECTION time so a loop never starts work
whose output would be discarded; the on-behalf chokepoint reads it too, and only a preset that
allows every action (``*``) lets a post out in the owner's name.

**The shape:**

    schedule  -->  preset  -->  loops  -->  loop settings

Schedules decide presets, presets decide loops, and loops decide their own settings. Time
enters in exactly ONE place — the schedule — so everything below it is a static declaration.
``allowed_actions`` is the one setting-shaped opinion a preset carries.

A :class:`ModeOverride` (≤1 row) is the manual layer above the schedule: a preset the
owner activated by hand, carrying the REASON it was set. It never expires: the row
stands until a person clears it, and ``expected_lift_at`` is advisory. It stores the
preset **by name** so a deleted preset fails open rather than cascading.
"""

import logging
from collections.abc import Mapping
from datetime import datetime
from typing import ClassVar

from django.core.exceptions import ValidationError
from django.db import models, transaction

from teatree.core.colleague_actions import ALL_ACTIONS, listed_allows, unknown_action_names
from teatree.core.modelkit.advisory_lock import advisory_transaction_lock
from teatree.core.models.loop import REMOVED_LOOP_NAMES
from teatree.core.models.mode_shape import backup_without_reclaim
from teatree.core.models.preset_totality import PresetNotTotalError, require_total_entries

OVERRIDE_LOCK = "mode-override"

logger = logging.getLogger(__name__)

TOKEN_OUTAGE_PRESET = "token-outage"  # noqa: S105 — a preset name, not a credential
# Marks an override this system engaged automatically (vs. one the user set), so
# the re-arm path clears only its OWN override and never a user's.
_AUTO_TOKEN_OUTAGE_REASON = "auto:token-outage (usage window parked)"  # noqa: S105 — an audit reason, not a credential


class ModeManager(models.Manager["Mode"]):
    def by_name(self, name: str) -> "Mode | None":
        return self.filter(name=name).first()

    def backfill_loop(self, loop_name: str) -> int:
        """Write ``False`` for *loop_name* into every preset with no opinion on it.

        A loop is quiet in every posture at birth: admitting it anywhere is a deliberate
        edit, never a side effect of the row appearing.
        """
        backfilled = 0
        for preset in self.all():
            stored = preset.entries if isinstance(preset.entries, dict) else {}
            if isinstance(stored.get(loop_name), bool):
                continue
            preset.entries = {**stored, loop_name: False}
            preset.save(update_fields=["entries", "updated_at"])
            backfilled += 1
        return backfilled


def validate_allowed_actions(value: object) -> None:
    """Refuse an allow-list that is not a list of registered action names (or ``*``)."""
    if not isinstance(value, list) or not all(isinstance(name, str) for name in value):
        msg = "allowed_actions must be a list of action names"
        raise ValidationError(msg)
    if unknown := unknown_action_names(value):
        msg = f"unknown colleague actions: {', '.join(unknown)}"
        raise ValidationError(msg)


def mask_refusal(name: str, entries: object) -> str:
    """Why *entries* cannot be mode *name*'s loop mask, else ``""``.

    The edit seams repair totality and refuse the consume-only shape on their own, so this
    is the ONE check for a writer that stores a whole mask as given: the Django admin and
    the config import.
    """
    try:
        total = require_total_entries(entries, preset_name=name)
    except PresetNotTotalError as error:
        return str(error)
    consuming = backup_without_reclaim(total)
    return f"preset {name!r} {consuming.detail}" if consuming is not None else ""


class Mode(models.Model):
    """One named operating **mode** — a total per-loop on/off table plus its colleague-action allow-list.

    The five shipped modes (``present`` / ``afk`` / ``maintenance`` / ``token-outage`` /
    ``off``) are postures, not intensities: no nesting invariant holds between them.
    """

    name = models.SlugField(max_length=64, unique=True)
    description = models.TextField(blank=True, default="")
    entries = models.JSONField(default=dict)
    allowed_actions = models.JSONField(default=list, blank=True, validators=[validate_allowed_actions])
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects: ClassVar[ModeManager] = ModeManager()

    class Meta:
        db_table = "teatree_loop_preset"
        ordering: ClassVar = ["name"]

    def __str__(self) -> str:
        return f"loop-preset<{self.name} ({self.entry_count} entries)>"

    def clean(self) -> None:
        """Refuse a mask :func:`mask_refusal` names — the guard for a surface that writes ``entries`` raw."""
        if refusal := mask_refusal(self.name, self.entries):
            raise ValidationError({"entries": refusal})

    @property
    def allows_every_action(self) -> bool:
        return isinstance(self.allowed_actions, list) and ALL_ACTIONS in self.allowed_actions

    def allows(self, action: str) -> bool:
        """Does this mode let *action* out? An unregistered action only under ``*``; see :func:`listed_allows`."""
        return isinstance(self.allowed_actions, list) and listed_allows(self.allowed_actions, action)

    def state_for(self, loop_name: str) -> bool:
        """Does this mode run *loop_name*? A loop the table does not name does NOT run.

        A total table names every live loop, so a miss means the row predates the loop or
        predates totality — either way the fail-safe answer is off, said loudly.
        """
        value = self.entries.get(loop_name) if isinstance(self.entries, dict) else None
        if isinstance(value, bool):
            return value
        logger.warning("preset %r holds no boolean opinion on loop %r — reading it OFF", self.name, loop_name)
        return False

    @property
    def live_entries(self) -> Mapping[str, object]:
        """``entries`` without the cells of a removed loop, whose stored row nothing reads any more."""
        stored = self.entries if isinstance(self.entries, dict) else {}
        return {loop: state for loop, state in stored.items() if loop not in REMOVED_LOOP_NAMES}

    @property
    def entry_count(self) -> int:
        return len(self.entries) if isinstance(self.entries, dict) else 0


class ModeOverrideManager(models.Manager["ModeOverride"]):
    def current(self) -> "ModeOverride | None":
        """The single override row, or ``None`` when nobody has set one."""
        return self.order_by("-set_at").first()

    def set_override(
        self, preset_name: str, *, reason: str, expected_lift_at: datetime | None = None
    ) -> "ModeOverride":
        """Replace any existing override with a single fresh row (the ≤1-row invariant).

        The reason is REQUIRED: without it nothing can judge whether the override still
        applies, so the only possible policy would be a timer. *expected_lift_at* is
        advisory — the admin list and the command show it, and nothing enforces it.

        The purge and the insert share one ``atomic`` block under an advisory lock: without it two
        writers each purge, each insert, and the table holds two rows that no constraint can express.
        """
        if not reason.strip():
            msg = f"a mode override on {preset_name!r} must carry the reason it was set"
            raise ValueError(msg)
        with transaction.atomic():
            advisory_transaction_lock(OVERRIDE_LOCK)
            self.all().delete()
            return self.create(preset_name=preset_name, expected_lift_at=expected_lift_at, reason=reason.strip())

    def clear(self) -> bool:
        deleted, _ = self.all().delete()
        return deleted > 0

    def auto_engage_token_outage(self, *, resets_at: datetime) -> bool:
        """Engage the token-outage preset until *resets_at* when a usage window parks.

        A no-op unless the :data:`TOKEN_OUTAGE_PRESET` preset
        exists. **Never overwrites an existing override** — a user ``--hold`` (or any
        live override) outranks — so it engages only when nothing is currently active.
        The override is marked auto-engaged so the re-arm path clears only its own.
        Returns ``True`` iff it engaged. The outranks-check and the write share one
        ``atomic`` block, so a ``--hold`` set between them is seen rather than purged.
        """
        if Mode.objects.by_name(TOKEN_OUTAGE_PRESET) is None:
            logger.warning("token-outage preset %r is absent — not engaging", TOKEN_OUTAGE_PRESET)
            return False
        with transaction.atomic():
            if self.current() is not None:
                return False
            self.set_override(TOKEN_OUTAGE_PRESET, expected_lift_at=resets_at, reason=_AUTO_TOKEN_OUTAGE_REASON)
        return True

    def clear_auto_engaged_token_outage(self) -> bool:
        """Clear an override THIS system auto-engaged on a park; leave a user override intact.

        Returns ``True`` iff an auto-engaged token-outage override was cleared. A user
        override (any other reason) is never touched — the re-arm must not undo an
        override the operator set by hand. Only the identified row is deleted: a
        table-wide purge takes any user override that landed beside it with it.
        """
        row = self.order_by("-set_at").first()
        if row is None or row.reason != _AUTO_TOKEN_OUTAGE_REASON:
            return False
        deleted, _ = self.filter(pk=row.pk).delete()
        return deleted > 0


class ModeOverride(models.Model):
    """The manual override — at most one row, pointing at a preset by name."""

    preset_name = models.CharField(max_length=64)
    #: When the owner EXPECTS to lift it — shown, never a TTL; no watcher reads it for a preset override.
    expected_lift_at = models.DateTimeField(null=True, blank=True)
    reason = models.TextField()
    set_at = models.DateTimeField(auto_now_add=True)

    objects: ClassVar[ModeOverrideManager] = ModeOverrideManager()

    class Meta:
        db_table = "teatree_loop_preset_override"
        ordering: ClassVar = ["-set_at"]

    def __str__(self) -> str:
        lift = "" if self.expected_lift_at is None else f" lift by {self.expected_lift_at.isoformat()}"
        return f"loop-preset-override<{self.preset_name}{lift}>"
