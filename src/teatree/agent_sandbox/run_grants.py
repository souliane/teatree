"""What a run is handed at its start, the same for every phase; each grant is recorded by the grant route."""

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial

from teatree.agent_sandbox.e2e_login import E2E_LOGIN_ENTRY, E2eLoginMissingError, e2e_login_for
from teatree.core.models import Task
from teatree.forge_writer.fingerprint import fingerprint
from teatree.ops.models import E2eLoginRefusal

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class RunGrants:
    login: str = field(default="", repr=False)
    #: The entries a test site refused with the value stored now; the run is not handed them.
    left_out: tuple[str, ...] = ()


def run_grants_for(task: Task, signs_in_to: str = "") -> RunGrants:
    """Every login the stores hold; only one the run signs in with (``"<tenant> <app>"``) stops it when missing.

    A login a test site refused is left out, so no run tries it again; the run that signs in with it is stopped by
    its own refusal check instead.
    """
    tenant = (*signs_in_to.split(), "")[0]
    left_out: list[str] = []
    login = _handed(task, partial(e2e_login_for, task), "", required=bool(tenant))
    if not tenant and login and _refused(E2E_LOGIN_ENTRY, login, left_out):
        login = ""
    if left_out:
        logger.warning("task %s is not handed %s: a test site refused it", task.pk, ", ".join(left_out))
    return RunGrants(login, tuple(left_out))


def _refused(entry: str, value: str, left_out: list[str]) -> bool:
    if not E2eLoginRefusal.objects.refuses(entry, fingerprint(value)):
        return False
    left_out.append(entry)
    return True


def _handed[T](task: Task, read: Callable[[], T], absent: T, *, required: bool) -> T:
    try:
        return read()
    except E2eLoginMissingError as exc:
        if required:
            raise
        logger.warning("task %s starts without a login it does not sign in with: %s", task.pk, exc)
        return absent
