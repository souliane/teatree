"""Serve a dashboard checkout for the visual QA browser in the same network namespace."""

import os
import signal
import sys
from importlib import import_module
from pathlib import Path
from types import FrameType

import django
from django.core.management import call_command
from django.db import DEFAULT_DB_ALIAS, connections

import teatree
from teatree.visual_qa_server import DATABASE_OVERRIDES, SCRATCH_PREFIX


def _stop_cleanly(_signum: int, _frame: FrameType | None) -> None:
    raise SystemExit(0)


def main() -> None:
    repo = Path(__file__).resolve().parents[2]
    imported = Path(teatree.__file__).resolve().parent
    expected = (repo / "src" / "teatree").resolve()
    if imported != expected:
        message = f"teatree imported from {imported}; expected checkout at {expected}"
        raise SystemExit(message)
    if os.environ.get("DJANGO_SETTINGS_MODULE") != "e2e.dash.settings":
        message = "visual QA requires e2e.dash.settings"
        raise SystemExit(message)
    if any(os.environ.get(key) for key in DATABASE_OVERRIDES):
        message = "visual QA refuses inherited database overrides"
        raise SystemExit(message)
    scratch = os.environ.get("XDG_DATA_HOME", "")
    if scratch != os.environ.get("TMPDIR") or not Path(scratch).name.startswith(SCRATCH_PREFIX):
        message = "visual QA requires an isolated scratch directory"
        raise SystemExit(message)

    sys.path.insert(0, str(repo))
    django.setup()
    signal.signal(signal.SIGTERM, _stop_cleanly)
    connection = connections[DEFAULT_DB_ALIAS]
    server_database = connection.settings_dict["NAME"]
    connection.creation.create_test_db(verbosity=0, autoclobber=True, serialize=False)
    try:
        import_module("e2e.dash.showcase").seed_showcase()
        port = int(os.environ["T3_VISUAL_QA_PORT"])
        call_command("runserver", f"127.0.0.1:{port}", use_reloader=False, verbosity=0)
    finally:
        connections.close_all()
        connection.creation.destroy_test_db(server_database, verbosity=0)


if __name__ == "__main__":
    main()
