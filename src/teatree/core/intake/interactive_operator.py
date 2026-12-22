"""Who runs this command, and which registered admin, if any, runs it at a terminal."""

import os
import sys

from teatree.core.models.errors import StartNotApprovedError
from teatree.core.models.operator_identity import current_identity
from teatree.core.overlay_loader import get_all_overlays
from teatree.utils.env import RUN_TASK_ENV
from teatree.utils.os_login import os_login
from teatree.utils.process_tree import PROC_ROOT, ancestry_carries


def acting_operator() -> str:
    """Who runs this command: the signed-in person, else the run's task, else the login at the terminal."""
    if identity := current_identity():
        return identity
    task = os.environ.get(RUN_TASK_ENV)
    return f"task:{task}" if task else f"operator:{os_login()}"


def interactive_operator() -> str:
    """``operator:<login>`` when a registered admin runs this at a terminal; empty in a headless agent run.

    Empty too when a process above it of the same owner carries a run, or what the kernel shows of one is unreadable.
    """
    if os.environ.get(RUN_TASK_ENV) or not (sys.stdin.isatty() and sys.stdout.isatty()):
        return ""
    if ancestry_carries(RUN_TASK_ENV, PROC_ROOT):
        return ""
    login = os_login()
    if not _is_registered_admin(login):
        msg = (
            f"start approval from the command line is recorded only for an admin, and {login} is not a registered "
            "admin; an admin answers the ticket's start card instead"
        )
        raise StartNotApprovedError(msg)
    return f"operator:{login}"


def _is_registered_admin(login: str) -> bool:
    lookups = (overlay.is_admin_login for overlay in get_all_overlays().values())
    return any(lookup(login) for lookup in lookups if lookup is not None)
