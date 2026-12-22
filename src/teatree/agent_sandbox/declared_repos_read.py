"""The privileged git reads the instance's repository declarations through the full interpreter.

The guard runs without site packages, so it has no store driver: it runs the row reader as a child, under the same
interpreter with its packages, given only the container's own settings, never the caller's environment.
"""

import json
import re
import sys
from collections.abc import Mapping
from pathlib import Path

from teatree.config.control_database import control_db_url
from teatree.config.repos_row import UNREADABLE_EXIT, RowRead
from teatree.utils.git_containment.process import run_git as _run

READ_SECONDS = 20.0
_SOURCE_ROOT = str(Path(__file__).resolve().parents[2])
#: The exception a child's last error line names, the only part of its text an unreadable answer carries.
_RAISED = re.compile(r"^(?:[A-Za-z_]\w*\.)*(?P<name>[A-Za-z_]\w*(?:Error|Exception))(?::|$)")


def read_declarations(env: Mapping[str, str]) -> RowRead:
    """The stored ``repos`` row; any failure to read it is an unreadable answer, which the push rules refuse on.

    A privileged role always reaches a control database, so settings that name none are a fault, never "nothing
    declared". An unreadable answer gives one fixed reason, with at most the name of the exception the child raised.
    """
    if not control_db_url(env):
        return _unreadable("the settings name no control database")
    try:
        done = _run(
            sys.executable,
            ["-P", "-m"],
            "teatree.config.repos_row",
            env={**env, "PYTHONPATH": _SOURCE_ROOT},
            timeout=READ_SECONDS,
        )
    except (OSError, TimeoutError) as exc:
        return _unreadable(f"the reader did not run to its end ({type(exc).__name__})")
    if done.returncode == UNREADABLE_EXIT:
        return _unreadable("the control database did not answer")
    if done.returncode != 0:
        raised = _raised(done.stderr)
        return _unreadable(f"the reader exited with status {done.returncode}{f' ({raised})' if raised else ''}")
    try:
        return RowRead(json.loads(done.stdout), readable=True)
    except ValueError:
        return _unreadable("the stored row is not valid")


def _unreadable(reason: str) -> RowRead:
    return RowRead(None, readable=False, reason=reason)


def _raised(stderr: bytes) -> str:
    lines = [line.strip() for line in stderr.decode("utf-8", "replace").splitlines() if line.strip()]
    found = _RAISED.match(lines[-1]) if lines else None
    return found["name"] if found else ""
