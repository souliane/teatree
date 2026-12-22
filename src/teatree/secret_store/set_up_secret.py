"""A secret the dashboard's own set-up obtained, such as its GitHub sign-in app's: stored through the secret writer."""

import time

from django.views.decorators.debug import sensitive_variables

from teatree.secret_store import secret_registry
from teatree.secret_store.factory_secrets import FactoryStoreError

#: The mounted files show a stored key well within this; until then the process that stored it serves its own copy.
_MOUNT_LAG_SECONDS = 600.0
_STORED_HERE: dict[str, tuple[str, float]] = {}


def covers(name: str) -> bool:
    row = secret_registry.find(name)
    return row is not None and row.set_up


def write_refusal(name: str) -> str:
    """Why *name* could not be stored now, empty when it could: the writer asks its store, and nothing changes."""
    from teatree.secret_writer.client import SecretWriterClient, SecretWriterError

    try:
        SecretWriterClient().check_set_up(secret_registry.cluster_id(name) or "")
    except SecretWriterError as exc:
        return str(exc)
    return ""


@sensitive_variables("value")
def store(name: str, value: str) -> None:
    """Store *value* under *name*; a refusal names why, never the value."""
    from teatree.secret_writer.client import SecretWriterClient, SecretWriterError

    try:
        SecretWriterClient().put_set_up(secret_registry.cluster_id(name) or "", value)
    except SecretWriterError as exc:
        message = f"{name!r} was not stored: {exc}"
        raise FactoryStoreError(message) from None
    _STORED_HERE[name] = (value, time.monotonic() + _MOUNT_LAG_SECONDS)


def stored_here(name: str) -> str:
    value, until = _STORED_HERE.get(name, ("", 0.0))
    return value if time.monotonic() < until else ""


def forget_stored() -> None:
    _STORED_HERE.clear()
