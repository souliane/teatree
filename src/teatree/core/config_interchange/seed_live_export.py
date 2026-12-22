"""The export half that reads the live seed rows: every shipped loop, preset and schedule as its row holds it.

:mod:`teatree.core.config_interchange.seed_tables` owns what a seed row is and how an import classifies one; this
module writes the shipped file's own tables back out with the live values in them.
"""

import tomlkit

from teatree.config.seed_defaults import LOOP_PRESETS_TABLE, SEED_TABLES
from teatree.core.config_interchange.seed_tables import SeedEmission, SeedExportGuard, WithheldSeedField, live_seed_rows
from teatree.core.models.config_setting import ConfigValue


def apply_live_rows(document: tomlkit.TOMLDocument, *, guard: SeedExportGuard) -> SeedEmission:
    """Set every shipped entry in *document*'s seed tables to what its live row holds, in place.

    The document is the shipped file, so its order, comments and the shipped-only fields stay as they
    are; only a value that DIFFERS from the live row is replaced, so an untouched row leaves its bytes
    alone. An entry with no live row keeps the shipped value, a live row the file does not ship is
    reported as unshipped, and a withheld field keeps the shipped value and is reported like any other.
    ``[loop_presets]`` holds each mode's ``entries``, one cell per loop.
    """
    withheld: list[WithheldSeedField] = []
    unshipped: list[str] = []
    live_modes: dict[str, dict[str, ConfigValue]] = {}
    for table in SEED_TABLES:
        live = live_seed_rows(table)
        shipped = document.get(table, {})
        unshipped.extend(f"{table}.{name}" for name in live if name not in shipped)
        for name, body in shipped.items():
            row = live.get(name)
            if row is None:
                continue
            for field, value in row.items():
                if field == "entries":
                    continue
                if (reason := guard.field_reason(field, value)) is not None:
                    withheld.append(WithheldSeedField(table, name, field, reason))
                elif body.get(field) != value:
                    body[field] = value
            if table == "modes":
                live_modes[name] = row
    withheld.extend(_apply_live_matrix(document, live_modes, guard))
    return SeedEmission(tuple(withheld), tuple(unshipped))


def _apply_live_matrix(
    document: tomlkit.TOMLDocument, live_modes: dict[str, dict[str, ConfigValue]], guard: SeedExportGuard
) -> list[WithheldSeedField]:
    matrix = document.get(LOOP_PRESETS_TABLE, {})
    withheld: list[WithheldSeedField] = []
    for mode, row in live_modes.items():
        entries = row.get("entries")
        if not isinstance(entries, dict):
            continue
        if (reason := guard.field_reason("entries", entries)) is not None:
            withheld.append(WithheldSeedField("modes", mode, "entries", reason))
            continue
        for loop, cells in matrix.items():
            state = entries.get(loop)
            if isinstance(state, bool) and cells.get(mode, False) is not state:
                cells[mode] = state
    return withheld
