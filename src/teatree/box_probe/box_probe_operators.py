"""The probe row for the people: a registry row nobody invited, and a user the registry no longer vouches for."""

from django.db import DatabaseError

from teatree.box_probe.box_probe_rows import Row, State
from teatree.operators.operator_link import link_gaps

OPERATORS_CHECK = "operators"


def operators_row() -> Row:
    try:
        gaps = link_gaps()
    except DatabaseError:
        return Row(OPERATORS_CHECK, State.WARN, "the operator registry could not be read from the control database")
    if not gaps.rows and not gaps.users:
        return Row(OPERATORS_CHECK, State.OK, "every active registry row is invited and every active user has a row")
    found = []
    if gaps.rows:
        found.append(f"registry rows not fully invited: {', '.join(gaps.rows)}")
    if gaps.users:
        found.append(f"users with no active registry row: {', '.join(gaps.users)}")
    return Row(OPERATORS_CHECK, State.WARN, f"{'; '.join(found)}. Invite with `t3 teatree operators invite <handle>`")
