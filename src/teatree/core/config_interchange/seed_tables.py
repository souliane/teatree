"""The SEED-table half of the config export/import — ``[loops]`` / ``[modes]`` / ``[schedules]``.

The shipped defaults an operator tunes are not only ``ConfigSetting`` keys: the loops,
modes and schedules are too. They ride the SAME override rule as a setting — only a field
tuned away from its ``defaults.toml`` seed is exported — but they live in their own models,
so they are a different concern from the ``ConfigSetting`` store's rows and live in their
own module; :mod:`teatree.core.config_interchange.migration` composes the two.

They are NOT exempt from the secret guard. A preset's ``entries`` is a table of setting
values, so a seed row can carry a credential coordinate exactly as a ``ConfigSetting`` row
can, and :func:`emit_seed_tables` therefore asks the caller's guard about each field. A
withheld field is DROPPED whole rather than emitted partially: the import classifies only
the fields a document carries, so an absent one leaves the target's own value alone, while a
partially-emitted table would silently delete the entries the guard removed.

The dependency runs one way: this module knows nothing of the export's row dataclasses. It
answers in :class:`SeedFieldDisposition`, and the caller maps each one onto its own
written / skipped / rejected shape.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

import tomlkit
from tomlkit import items as tomlkit_items

from teatree.config.seed_defaults import (
    LOOP_PRESETS_TABLE,
    SEED_ROW_FIELDS,
    SEED_TABLES,
    classify_seed_field,
    seed_divergences,
    shipped_seed_table,
)
from teatree.core.mode_resolution import reject_unattended_posture_write
from teatree.core.models import Loop, Mode, ModeSchedule
from teatree.core.models.config_setting import ConfigValue
from teatree.core.models.loop_preset import mask_refusal

#: The model each seed table's rows live in — the DB half of ``SEED_ROW_FIELDS``.
_SEED_MODELS = {"loops": Loop, "modes": Mode, "schedules": ModeSchedule}

#: Renders one ``{key: value}`` mapping as a key-sorted TOML table.
type SortedTableFactory = Callable[[dict[str, ConfigValue]], tomlkit_items.Table]


@dataclass(frozen=True, slots=True)
class WithheldSeedField:
    """One seed field the secret guard kept out of a shared export."""

    table: str
    name: str
    field: str
    reason: str

    @property
    def scope(self) -> str:
        return f"{self.table}.{self.name}"


@dataclass(frozen=True, slots=True)
class SeedFieldDisposition:
    """One seed field an import classified, and what the classifier decided about it."""

    table: str
    name: str
    field: str
    value: ConfigValue
    kind: str  # "write" / "skip" / "reject"
    reason: str

    @property
    def scope(self) -> str:
        """The row's scope label in an import report — ``<family>.<entry name>``."""
        return f"{self.table}.{self.name}"


def live_seed_rows(table: str) -> dict[str, dict[str, ConfigValue]]:
    """Every row of *table*'s model as ``{name: {seed field: value}}``, nulls omitted.

    TOML has no null, so a nullable column sitting empty has nothing to write — and the
    importer reads an absent key as "leave this alone", which is what an empty column
    means. Carrying the ``None`` through instead would raise ``ConvertError`` and fail
    the whole export for one cleared column.
    """
    fields = SEED_ROW_FIELDS[table]
    return {
        row.name: {
            seed_field: value
            for seed_field, (attr, _type) in fields.items()
            if (value := _live_value(row, attr)) is not None
        }
        for row in _SEED_MODELS[table].objects.all()
    }


def _live_value(row: Loop | Mode | ModeSchedule, attr: str) -> ConfigValue | None:
    return row.live_entries if isinstance(row, Mode) and attr == "entries" else getattr(row, attr)


class SeedExportGuard(Protocol):
    """What the seed emitter asks of the export's guard about one field."""

    def field_reason(self, key: str, value: ConfigValue) -> str | None: ...


@dataclass(frozen=True, slots=True)
class SeedEmission:
    """What :func:`emit_seed_tables` kept out: guarded fields, and entries no import can place."""

    withheld: tuple[WithheldSeedField, ...]
    unshipped: tuple[str, ...]  # "<family>.<name>"


def emit_seed_tables(
    document: tomlkit.TOMLDocument, sorted_table: SortedTableFactory, *, guard: SeedExportGuard
) -> SeedEmission:
    """Attach a ``[<family>.<name>]`` sub-table per seed row that diverges from its default.

    *sorted_table* is the caller's key-sorted table renderer, so the seed tables and the
    settings tables come out of one formatting path. An entry ``defaults.toml`` does not ship is dropped, because the
    import only restores tuning onto shipped rows and would refuse the whole file on it.
    Every other field goes through *guard*, and a withheld one is dropped and reported back
    so the caller names it exactly as it names a withheld ``ConfigSetting`` row.
    """
    withheld: list[WithheldSeedField] = []
    unshipped: list[str] = []
    for table in SEED_TABLES:
        shipped = shipped_seed_table(table)
        shareable = {}
        for name, body in seed_divergences(table, live_seed_rows(table)).items():
            if name not in shipped:
                unshipped.append(f"{table}.{name}")
                continue
            kept, dropped = _shareable_fields(table, name, body, guard)
            withheld.extend(dropped)
            if kept:
                shareable[name] = kept
        if not shareable:
            continue
        family = tomlkit.table(is_super_table=True)
        for name in sorted(shareable):
            family[name] = sorted_table(shareable[name])
        document[table] = family
    return SeedEmission(tuple(withheld), tuple(unshipped))


def _shareable_fields(
    table: str, name: str, body: dict[str, ConfigValue], guard: SeedExportGuard
) -> tuple[dict[str, ConfigValue], list[WithheldSeedField]]:
    kept: dict[str, ConfigValue] = {}
    dropped = []
    for field, value in body.items():
        if (reason := guard.field_reason(field, value)) is not None:
            dropped.append(WithheldSeedField(table, name, field, reason))
        else:
            kept[field] = value
    return kept, dropped


def folded_modes(doc: dict[str, Any]) -> dict[str, Any]:
    """The document's ``[modes.<name>]`` tables, each holding the ``entries`` its ``[loop_presets]`` column states.

    A cell is that loop's state in that mode and an absent cell is off, as the shipped file reads it.
    The matrix wins over a ``[modes.<name>.entries]`` table that names the same loop, and a loop
    neither names keeps the live row's state, so a file can describe a mode incompletely without
    turning the loops it does not name off. On an ordinary import a cell that only restates the
    shipped value keeps the live row's state too: importing the shipped file never undoes an
    operator's tuning. A cell that is not a boolean is left out here and refused by
    :func:`classify_seed_rows`.
    """
    modes = {name: dict(body) for name, body in doc.get("modes", {}).items() if isinstance(body, dict)}
    shipped = shipped_seed_table("modes")
    rows = _matrix_rows(doc)
    for mode in {mode for row in rows.values() for mode in row}:
        body = modes.setdefault(mode, {})
        stated = body.get("entries")
        live = Mode.objects.filter(name=mode).first()
        live_entries = live.live_entries if live is not None else {}
        shipped_entries = (shipped.get(mode) or {}).get("entries") or {}
        cells = {}
        for loop, row in rows.items():
            cell = row.get(mode, False)
            if not isinstance(cell, bool):
                continue
            restates_shipped = loop in live_entries and cell == shipped_entries.get(loop, False)
            if not restates_shipped or (isinstance(stated, dict) and loop in stated):
                cells[loop] = cell
        body["entries"] = {**live_entries, **(stated if isinstance(stated, dict) else {}), **cells}
    return modes


def _matrix_rows(doc: dict[str, Any]) -> dict[str, dict[str, Any]]:
    matrix = doc.get(LOOP_PRESETS_TABLE)
    return {loop: row for loop, row in matrix.items() if isinstance(row, dict)} if isinstance(matrix, dict) else {}


def _invalid_matrix_cells(doc: dict[str, Any]) -> list[SeedFieldDisposition]:
    """A ``[loop_presets]`` cell that is not ``true`` or ``false`` refuses the import instead of reading as off."""
    return [
        SeedFieldDisposition(
            "modes", mode, "entries", cell, "reject", f"invalid: {LOOP_PRESETS_TABLE}.{loop}.{mode} must be a boolean"
        )
        for loop, row in _matrix_rows(doc).items()
        for mode, cell in row.items()
        if not isinstance(cell, bool)
    ]


def classify_seed_rows(doc: dict[str, Any]) -> list[SeedFieldDisposition]:
    """Classify every seed field the document carries against what ``defaults.toml`` ships."""
    dispositions = _invalid_matrix_cells(doc)
    tables = {
        "loops": doc.get("loops", {}),
        "modes": folded_modes(doc),
        "schedules": doc.get("schedules", {}),
    }
    for table in SEED_TABLES:
        for name, entry in tables[table].items():
            if not isinstance(entry, dict):
                continue
            for field, value in entry.items():
                kind, reason = classify_seed_field(table, name, field, value)
                dispositions.append(SeedFieldDisposition(table, name, field, value, kind, reason))
    return dispositions


def holds_value(entry: SeedFieldDisposition) -> bool:
    """Whether the row *entry* targets already holds that value — a write with nothing to write.

    ``classify_seed_field`` compares against what ``defaults.toml`` SHIPS, so a field an
    operator tuned reads ``write`` on the way back in even when the live row is the very
    place the exported value came from. The interchange's own round trip is that case,
    so the live value is the second half of the question.
    """
    attribute, _type = SEED_ROW_FIELDS[entry.table][entry.field]
    row = _SEED_MODELS[entry.table].objects.filter(name=entry.name).first()
    return row is not None and _live_value(row, attribute) == entry.value


def unseeded_entries(writes: list[SeedFieldDisposition]) -> set[tuple[str, str]]:
    """The ``(table, name)`` pairs *writes* target that have no DB row yet.

    An entry the shipped file carries can still have no row on a box that never ran the
    install seed, so the caller refuses the whole import rather than letting a write raise
    mid-run.
    """
    return {(w.table, w.name) for w in writes if not _SEED_MODELS[w.table].objects.filter(name=w.name).exists()}


def mask_refusals(writes: list[SeedFieldDisposition]) -> list[tuple[SeedFieldDisposition, str]]:
    """Each ``modes.<name>.entries`` write :func:`mask_refusal` refuses, with the reason.

    An import stores a mask as given, so it answers to the rule ``Mode.clean()`` holds rather
    than the per-column check :func:`write_seed_field` runs.
    """
    return [
        (write, reason)
        for write in writes
        if write.table == "modes" and write.field == "entries" and (reason := mask_refusal(write.name, write.value))
    ]


def write_seed_field(table: str, name: str, field: str, value: ConfigValue) -> None:
    """Set one seed field onto the row it names — never creating one.

    An import RESTORES an operator's tuning onto objects the install seed already made; it
    never conjures a loop teatree does not ship (the classifier refuses an entry the file
    does not carry, and the caller refuses one whose row is not seeded yet).

    The written column is validated by its OWN field validators before it lands, so a value
    the classifier's type check admits but the column refuses — an unknown colleague action in
    ``allowed_actions``, a string past its length — raises ``ValidationError`` instead of being stored as
    something every later reader silently mis-resolves. Scoped to the one column being
    written: a whole-row ``full_clean`` would assert cross-field invariants about state this
    write never touched, so an unrelated pre-existing problem would refuse a good write.
    """
    attr, _type = SEED_ROW_FIELDS[table][field]
    if attr == "allowed_actions":
        reject_unattended_posture_write(f"the colleague actions of preset {name!r}", authorized_by="")
    row = _SEED_MODELS[table].objects.get(name=name)
    setattr(row, attr, value)
    row.clean_fields(exclude=[name for name in _column_names(row) if name != attr])
    row.save(update_fields=[attr, "updated_at"])


def _column_names(row: Loop | Mode | ModeSchedule) -> list[str]:
    return [field.name for field in row._meta.get_fields() if hasattr(field, "attname")]  # noqa: SLF001 — Django's own model metadata API
