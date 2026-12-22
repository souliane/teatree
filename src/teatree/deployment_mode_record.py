"""The deployment mode an instance recorded in its control database at first init, read before any settings load.

Init records it once (``python -m teatree deployment_mode record``), and only the admin verb
``python -m teatree deployment_mode change`` changes it. Every role that reaches the control database runs
``python -m teatree.deployment_mode_record check`` before it starts: a setup recorded as ``personal`` refuses to start
while its mode setting is missing, and any role refuses a setting that disagrees with the record
(:func:`teatree.deployment_mode.start_refusal`). A role with no control database, or a database without the table
yet, starts as it always has; one whose database cannot be read is warned and starts on its setting.
"""

import os
import sys
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING

from teatree.config.cold_db import ColdReadError, read_readonly
from teatree.config.control_database import control_db_url
from teatree.deploy_roles import EX_BAD_CALL, EX_USAGE
from teatree.deployment_mode import DeploymentMode, start_refusal

if TYPE_CHECKING:
    import psycopg2.extensions

RECORD_TABLE = "teatree_deployment_mode_record"
RECORD_ID = 1
_TABLE_EXISTS = "SELECT to_regclass(%s) IS NOT NULL"
_RECORDED = "SELECT mode FROM teatree_deployment_mode_record WHERE id = %s"


class RecordUnreadableError(RuntimeError):
    pass


def _read(cursor: "psycopg2.extensions.cursor") -> str | None:
    cursor.execute(_TABLE_EXISTS, (RECORD_TABLE,))
    if not (found := cursor.fetchone()) or not found[0]:
        return None
    cursor.execute(_RECORDED, (RECORD_ID,))
    row = cursor.fetchone()
    return str(row[0]) if row else None


def recorded_mode(url: str) -> DeploymentMode | None:
    """The mode the control database at *url* recorded; ``None`` before the table or its one row exists."""
    try:
        value = read_readonly(url, _read)
    except ColdReadError as exc:
        raise RecordUnreadableError(str(exc)) from exc
    try:
        return None if value is None else DeploymentMode(value)
    except ValueError:
        msg = f"the recorded mode {value!r} is not a deployment mode"
        raise RecordUnreadableError(msg) from None


def check(env: Mapping[str, str] | None = None) -> int:
    if not (url := control_db_url(os.environ if env is None else env)):
        return 0
    try:
        recorded = recorded_mode(url)
    except RecordUnreadableError as exc:
        sys.stderr.write(f"deployment-mode: WARN the recorded mode was not read ({exc}); starting on the setting\n")
        return 0
    if refusal := start_refusal(recorded, env):
        sys.stderr.write(f"deployment-mode: FATAL refusing to start: {refusal}\n")
        return EX_USAGE
    sys.stdout.write(f"deployment-mode: recorded {recorded or 'nothing yet'}\n")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    match list(sys.argv[1:] if argv is None else argv):
        case ["check"]:
            return check()
        case _:
            sys.stderr.write("usage: python -m teatree.deployment_mode_record check\n")
            return EX_BAD_CALL


if __name__ == "__main__":
    raise SystemExit(main())
