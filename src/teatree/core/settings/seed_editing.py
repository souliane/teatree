"""Editing one SEED field — a loop's, preset's or schedule's own row — through the dashboard's seed endpoint.

The shipped defaults an operator tunes are not only ``ConfigSetting`` keys: a loop's cadence
and description, a preset's entries and egress, a schedule's timezone are all seeded from
``defaults.toml`` and carried by ``config_setting export``/``import``.

**A field a dedicated editor OWNS is refused here.** A cadence pair is written through
``set_loop_cadence``, which holds the grid and the prompt/script invariant
:meth:`teatree.core.models.Loop.clean` refuses without; a preset's ``entries`` is written
through the preset editor, which repairs the totality every write seam guarantees. A second
writer reaching those columns raw would bypass the repair, so :data:`FIELD_OWNERS` refuses
them and NAMES the editor that owns them — the same shape the settings grid uses to say
why an env-pinned cell cannot be written.

Everything else routes through the interchange's own two seams:
:func:`~teatree.config.seed_defaults.classify_seed_field` decides whether the value may be
written at all, and :func:`~teatree.core.config_interchange.seed_tables.write_seed_field`
writes it. One validator and one writer for the import path and the dashboard alike — a second
derivation is how "what may a seed field hold" drifts into two answers.
"""

import json
from typing import Final

from django.core.exceptions import ObjectDoesNotExist, ValidationError

from teatree.config.seed_defaults import SEED_ROW_FIELDS, classify_seed_field
from teatree.core.config_interchange.seed_tables import write_seed_field

#: Seed fields a dedicated editor owns, and the sentence naming it. Read as: the seed
#: endpoint may not write this, because that editor holds an invariant a raw write skips.
FIELD_OWNERS: Final[dict[tuple[str, str], str]] = {
    ("loops", "delay_seconds"): "cadence is edited on the loops page, which holds the interval grid",
    ("loops", "daily_at"): "cadence is edited on the loops page, which holds the interval grid",
    ("modes", "entries"): "a preset's loop table is edited on the schedule and preset editor, which keeps it total",
}

_NOT_IN_INTERCHANGE: Final = "the interchange does not carry this field, so there is no row to write"
_NOT_PRESENT: Final = "{table}.{name} is not present on this instance, so there is no row to write"


def write_refusal(table: str, field: str) -> str:
    """Why *field* of *table* cannot be written through the seed endpoint, or ``""``."""
    if field not in SEED_ROW_FIELDS.get(table, {}):
        return _NOT_IN_INTERCHANGE
    return FIELD_OWNERS.get((table, field), "")


def write_seed_cell(table: str, name: str, field: str, submitted: str) -> str:
    """Write *submitted* onto one seed field; ``""`` when it landed, else why it was refused.

    The submitted text is the JSON literal a settings cell posts, so both endpoints take one
    gesture. Every refusal is decided here, which leaves the view one branch.
    """
    if refusal := write_refusal(table, field):
        return refusal
    try:
        value = json.loads(submitted)
    except json.JSONDecodeError as exc:
        return f"invalid JSON value: {exc}"
    kind, reason = classify_seed_field(table, name, field, value)
    if kind == "reject":
        return f"invalid value for {table}.{name}.{field}: {reason}"
    # `skip` means only "equal to what the FILE ships", never "equal to what the ROW holds".
    # An operator moving a tuned row BACK to its shipped value is
    # exactly that case, so honouring the skip here would report a write that never happened.
    # The write is idempotent, so both dispositions take it.
    try:
        write_seed_field(table, name, field, value)
    except ValidationError as exc:
        return f"invalid value for {table}.{name}.{field}: {exc.messages[0]}"
    except ObjectDoesNotExist:
        return _NOT_PRESENT.format(table=table, name=name)
    return ""


__all__ = ["FIELD_OWNERS", "write_seed_cell"]
