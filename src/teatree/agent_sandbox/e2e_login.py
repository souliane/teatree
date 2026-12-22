"""The tenant test login a run signs in with: the worker reads it, hands it to the slot, records it."""

from teatree.core.models import Task
from teatree.forge_identity import grants
from teatree.forge_identity.types import Action, Identity, Kind
from teatree.forge_writer.fingerprint import fingerprint
from teatree.secret_store import secret_registry
from teatree.secret_store.pass_store import pass_required
from teatree.utils.gitlab_project_path import project_of_item_url

E2E_LOGIN_ENTRY = secret_registry.E2E_LOGIN.label
LOGIN_MISSING_WORDS = "the e2e test login is not readable from"


class E2eLoginMissingError(RuntimeError):
    pass


def e2e_login_for(task: Task) -> str:
    """The login the slot of *task* is handed, written to the ledger as a grant."""
    try:
        password = shared_login()
    except RuntimeError as exc:
        msg = f"{LOGIN_MISSING_WORDS} the secret store ({E2E_LOGIN_ENTRY}), so the specs cannot sign in: {exc}"
        raise E2eLoginMissingError(msg) from exc
    identity = Identity(
        Kind.TEST_LOGIN,
        E2E_LOGIN_ENTRY,
        project_of_item_url(task.ticket.issue_url),
        Action.E2E_LOGIN,
        rung=0,
        fingerprint=fingerprint(password),
    )
    grants.record(identity, why=f"the {task.phase} run of ticket {task.ticket.pk} signs in with {E2E_LOGIN_ENTRY}")
    return password


def shared_login() -> str:
    """The password every run signs in with, read from the secret store."""
    return pass_required(E2E_LOGIN_ENTRY)
