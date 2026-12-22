"""One read of a Secret Manager secret by name, for the secrets the writer reads.

A venue that mounts its secrets as files (``FACTORY_SECRET_DIR``, one file per secret id) is read from the file,
the cluster container's before the host one's: the writer there holds no identity to ask Secret Manager with.
"""

import re
from dataclasses import dataclass

from teatree.secret_store import secret_registry
from teatree.secret_store.factory_secrets import latest_version_command, secret_project
from teatree.utils.mounted_secrets import mounted_payload
from teatree.utils.run import TimeoutExpired, run_bounded_group

DEFAULT_TIMEOUT_SECONDS = 30.0

PERMISSION_DENIED = "permission_denied"
NOT_FOUND = "not_found"
NO_CREDENTIAL = "no_credential"
UNAVAILABLE = "unavailable"
INVALID = "invalid"
GCP_ENTRY = "secret_manager"

NO_CREDENTIAL_TEXT = re.compile(
    r"do not currently have an active account|default credentials|determine credentials|reauthentication"
    r"|problem refreshing your current auth tokens|metadata server unavailable|metadata service"
    r"|unable to connect|failed to connect|connection (?:refused|reset)|timed out|name or service not known"
    r"|network is unreachable|max retries exceeded",
    re.IGNORECASE,
)
#: Secret Manager's own answers, each with the class it is reported as; any of them proves the API was reached.
_API_ANSWERS = (
    (re.compile(r"PERMISSION_DENIED|IAM_PERMISSION_DENIED|HttpError 403"), PERMISSION_DENIED),
    (re.compile(r"NOT_FOUND|HttpError 404"), NOT_FOUND),
    (re.compile(r"FAILED_PRECONDITION|INVALID_ARGUMENT"), INVALID),
    (re.compile(r"UNAUTHENTICATED|HttpError 401"), NO_CREDENTIAL),
)


@dataclass(frozen=True, slots=True)
class SecretAnswer:
    text: str
    source: str


class SecretUnreadableError(RuntimeError):
    def __init__(self, message: str, error_class: str = UNAVAILABLE, source: str = GCP_ENTRY) -> None:
        super().__init__(message)
        self.error_class = error_class
        self.source = source


def answered_by_the_api(stderr: str) -> bool:
    return any(pattern.search(stderr) for pattern, _ in _API_ANSWERS)


def classify(stderr: str) -> str:
    answered = next((error_class for pattern, error_class in _API_ANSWERS if pattern.search(stderr)), "")
    return answered or (NO_CREDENTIAL if NO_CREDENTIAL_TEXT.search(stderr) else UNAVAILABLE)


def fetch_secret(name: str, *, timeout: float = DEFAULT_TIMEOUT_SECONDS) -> str:
    for mounted_name in (secret_registry.cluster_id_of(name), name):
        mounted = mounted_payload(mounted_name) if mounted_name else None
        if mounted is not None:
            return mounted
    command = latest_version_command(name, secret_project())
    try:
        done = run_bounded_group(command, timeout=timeout, expected_codes=None)
    except (OSError, TimeoutExpired) as exc:
        msg = f"{type(exc).__name__} ({UNAVAILABLE})"
        raise SecretUnreadableError(msg) from exc
    if done.returncode != 0:
        error_class = classify(done.stderr)
        msg = f"gcloud exited {done.returncode} ({error_class})"
        raise SecretUnreadableError(msg, error_class)
    return done.stdout
