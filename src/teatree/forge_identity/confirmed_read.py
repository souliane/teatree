"""A stored entry read until it answers: one flaky read must not stand for "nothing is stored"."""

from collections.abc import Callable

from teatree.utils.secrets import SecretStoreError

READ_ATTEMPTS = 3


def confirmed_read(read: Callable[[], str]) -> str:
    """The entry's value; ``""`` only when every attempt found nothing, and the last error when every attempt failed."""
    for attempt in range(1, READ_ATTEMPTS + 1):
        try:
            value = read()
        except SecretStoreError:
            if attempt == READ_ATTEMPTS:
                raise
        else:
            if value:
                return value
    return ""
