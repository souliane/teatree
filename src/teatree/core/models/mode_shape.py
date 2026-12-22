"""The ONE structural invariant a mode's loop mask must satisfy, whoever wrote it.

**A mask that keeps the box WRITING must leave something that can free the space.**
``db_backup`` consumes disk on a cadence and never frees any; ``resource_pressure`` is what
frees it. A mask admitting the writer while the reclaim loop is quiet can only ever consume, and
it is reached exactly when an operator grabs a stop-everything posture mid-incident.

``off`` means off: a mask may quiet every loop, and what that strands (no Slack control
path, no stack reaping) is reported rather than refused.

The rule is a property of the MASK rather than of one named mode, so it holds for an
operator-written mode as much as a shipped one, and it is PURE over the mask: a total
table names every loop, so nothing has to be resolved against a base column to judge it.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from teatree.personal_actions import PERSONAL_ACTIONS_SETTING, is_restricted

if TYPE_CHECKING:
    from teatree.core.models.loop_preset import Mode

#: The load-bearing subset that RECLAIMS disk — with every one quiet nothing frees space.
DISK_RECLAIM_LOOPS: tuple[str, ...] = ("resource_pressure",)

#: The loop that CONSUMES disk on a cadence: a backup pass writes, it never frees.
BACKUP_LOOP = "db_backup"


@dataclass(frozen=True, slots=True)
class BackupWithoutReclaim:
    """A mask that keeps writing backups with nothing left that can free the space."""

    quieted_reclaim: tuple[str, ...]

    @property
    def detail(self) -> str:
        remedy = " ".join(f"`t3 loop preset edit <mode> --set {loop}=on`" for loop in self.quieted_reclaim)
        return (
            f"keeps {BACKUP_LOOP} admitted while every reclaim loop is quiet "
            f"({', '.join(self.quieted_reclaim)}) — the box goes on writing backups with nothing that can free "
            f"the space, so this mask can only ever consume disk. Admit the reclaim loops ({remedy}), or mask "
            f"{BACKUP_LOOP} off too."
        )


def backup_without_reclaim(entries: Mapping[str, object]) -> BackupWithoutReclaim | None:
    """The consume-without-relief shape in *entries*, or ``None`` when something can free disk."""
    if entries.get(BACKUP_LOOP) is not True:
        return None
    quieted = tuple(loop for loop in DISK_RECLAIM_LOOPS if entries.get(loop) is not True)
    if len(quieted) < len(DISK_RECLAIM_LOOPS):
        return None
    return BackupWithoutReclaim(quieted_reclaim=quieted)


def ceiling_refusal(mode: "Mode") -> str:
    """Why *mode* exceeds the instance's action list (it allows every action while a list is in force), else ``""``."""
    if mode.allows_every_action and is_restricted():
        return (
            f"preset {mode.name} allows every action, which this instance's {PERSONAL_ACTIONS_SETTING} list refuses; "
            f"use a preset that lists its actions, or list them here: `t3 loop preset apply-shipped {mode.name}`"
        )
    return ""


def switch_refusal(modes: Iterable["Mode"], *, switch: str) -> str:
    """Why *switch* would put a consuming mask or a preset beyond the ceiling in force, else ``""``."""
    for mode in modes:
        if beyond := ceiling_refusal(mode):
            return f"{switch} refused: {beyond}."
        entries = mode.entries if isinstance(mode.entries, Mapping) else {}
        if (consuming := backup_without_reclaim(entries)) is not None:
            return (
                f"{switch} refused: preset {mode.name} keeps {BACKUP_LOOP} on with "
                f"{' and '.join(consuming.quieted_reclaim)} off, so nothing would free the disk the backups fill. "
                f"Turn one of them on in {mode.name} first (the Schedule page, or "
                f"`t3 loop preset edit {mode.name} --set resource_pressure=on`)."
            )
    return ""
