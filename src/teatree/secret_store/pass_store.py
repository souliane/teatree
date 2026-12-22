"""Thin wrapper around the core secret reader, and the one home of how a read that falls back is reported."""

import logging

from teatree.secret_store import secret_registry
from teatree.utils.mounted_secrets import mount_directory
from teatree.utils.secrets import read_pass, read_pass_required, secret_store_ready

logger = logging.getLogger(__name__)

_ABSENT = "secret %r not found in the secret store — using the provided default"
_NOT_READY = "secret %r cannot be read yet: the secret store is not ready — using the provided default"
_reported: set[tuple[str, str]] = set()


def forget_reported() -> None:
    """Report every entry again, as a new process would."""
    _reported.clear()


def report_once(message: str, entry: str) -> None:
    if (message, entry) in _reported:
        return
    _reported.add((message, entry))
    logger.warning(message, entry)


def pass_or_default(entry: str, default: str = "") -> str:
    """Read a secret, or return *default* and say why once per entry: the store is not ready, or the entry is absent.

    An absent entry the registry keeps on another kind of machine falls back without a word.
    """
    if value := read_pass(entry):
        return value
    if not secret_store_ready():
        report_once(_NOT_READY, entry)
    elif not secret_registry.kept_elsewhere(entry, deployed=mount_directory() is not None):
        report_once(_ABSENT, entry)
    return default


def pass_required(entry: str) -> str:
    """Read a secret from the secret store, raising ``RuntimeError`` if the entry is missing.

    Use this instead of :func:`pass_or_default` when a silent fallback would
    cause a hard-to-diagnose downstream failure (e.g. an E2E run authenticating
    with the wrong password and receiving a 401).
    """
    return read_pass_required(entry)
