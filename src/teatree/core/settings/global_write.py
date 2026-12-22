"""A write at the global scope, folding the overlay rows the resolver still layers over it.

The resolver reads a stored overlay-scope row above the global one, and no write surface names an
overlay any more. A global write beside such a row would report success while the overlay's value
stayed in force, so the CLI and the dashboard both write through here: the key's overlay rows are
folded into the write (each recorded as a ``CLEAR`` in the change history), and the value just
written is the one in force. Only a key the resolver layers overlay rows for is folded.
"""

from dataclasses import dataclass

from django.db import transaction

from teatree.config.setting_registries import OVERLAY_OVERRIDABLE_SETTINGS
from teatree.config.value_visibility import MASKED, withholds_value
from teatree.core.models.config_setting import GLOBAL_SCOPE, ConfigSetting, ConfigValue
from teatree.core.settings.config_setting_history import ClearHistory, clear_with_history


@dataclass(frozen=True, slots=True)
class FoldedRow:
    scope: str
    value: ConfigValue


@dataclass(frozen=True, slots=True)
class GlobalClear:
    global_row: ClearHistory | None
    folded: tuple[FoldedRow, ...]

    @property
    def removed_anything(self) -> bool:
        return self.global_row is not None or bool(self.folded)


def folded_note(key: str, folded: tuple[FoldedRow, ...]) -> str:
    if not folded:
        return ""
    rows = ", ".join(f"{row.scope}={(MASKED if withholds_value(key, row.value) else row.value)!r}" for row in folded)
    return f"  folded overlay rows: {rows}"


def _fold_shadowing_rows(key: str) -> tuple[FoldedRow, ...]:
    if key not in OVERLAY_OVERRIDABLE_SETTINGS:
        return ()
    rows = ConfigSetting.objects.filter(key=key).exclude(scope=GLOBAL_SCOPE).order_by("scope")
    folded = tuple(FoldedRow(row.scope, row.value) for row in rows)
    for row in folded:
        ConfigSetting.objects.clear(key, scope=row.scope)
    return folded


def set_global(key: str, value: ConfigValue) -> tuple[FoldedRow, ...]:
    with transaction.atomic(using=ConfigSetting.objects.db):
        ConfigSetting.objects.set_value(key, value)
        return _fold_shadowing_rows(key)


def clear_global(key: str) -> GlobalClear:
    with transaction.atomic(using=ConfigSetting.objects.db):
        return GlobalClear(clear_with_history(key, GLOBAL_SCOPE), _fold_shadowing_rows(key))
