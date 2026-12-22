"""The probe rows where the database and the running code must agree: the schema, and the names rows store."""

from teatree.box_probe import box_names
from teatree.box_probe.box_probe_rows import Row, State
from teatree.core.process_freshness import code_behind_schema
from teatree.core.schema_readiness import schema_admission_block_reason

SCHEMA_CHECK = "schema"
STORED_NAMES_CHECK = "stored-names"


def schema_row() -> Row:
    if reason := schema_admission_block_reason() or code_behind_schema():
        return Row(SCHEMA_CHECK, State.RED, f"the worker claims no task: {reason}")
    return Row(SCHEMA_CHECK, State.OK, "the database and the running code agree on the schema")


def stored_names_row() -> Row:
    """WARN only: a name nothing reads leaves the factory usable, so it never holds a deploy back."""
    kinds = box_names.snapshot()
    unknown = [f"{kind.kind} {name.name} ({name.rows} rows)" for kind in kinds for name in kind.unknown]
    unreadable = [f"{kind.kind} ({kind.unreadable})" for kind in kinds if kind.unreadable]
    if not unknown and not unreadable:
        return Row(
            STORED_NAMES_CHECK, State.OK, "every stored loop, setting, task and overlay name is one the code knows"
        )
    found = []
    if unknown:
        found.append(f"names the running code does not know: {', '.join(unknown)}")
    if unreadable:
        found.append(f"could not read {', '.join(unreadable)}")
    return Row(STORED_NAMES_CHECK, State.WARN, f"{'; '.join(found)}. List them with `t3 teatree box names`")


def schema_rows() -> list[Row]:
    return [schema_row(), stored_names_row()]
